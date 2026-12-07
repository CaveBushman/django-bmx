import logging
from django.conf import settings
from django.contrib import admin
from django.db.models import Q, Count
from django.utils.translation import gettext_lazy as _
from django.utils.safestring import mark_safe
from django.utils.html import format_html, escape
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.core.exceptions import ValidationError
from django.core.exceptions import MultipleObjectsReturned
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.urls import NoReverseMatch
from django.shortcuts import redirect
from django.http import HttpResponseRedirect
from .models import Event, EventControlSyncLog, EventType, Result, EntryClasses, Entry, EntryForeign, EntryAuditLog, FinanceAuditLog, SeasonSettings, CreditTransaction, DebetTransaction, StripeFee, EventProposition, normalize_uci_id
from .models_events import EventPhoto
from rider.models import ForeignRider
from django.utils.timezone import now
from datetime import timedelta
from django.contrib import messages

from event.services.checkout_refunds import apply_entry_checkout
from accounts.push_notifications import send_to_users
from bmx.admin_widgets import copy_row, panel

audit_logger = logging.getLogger("audit")


def create_finance_audit_log(*, actor, action, source, target_model, obj, note=""):
    FinanceAuditLog.objects.create(
        actor=actor,
        action=action,
        source=source,
        target_model=target_model,
        target_object_id=obj.pk,
        target_user_id_snapshot=getattr(obj, "user_id", None),
        amount_snapshot=getattr(obj, "amount", 0) or 0,
        transaction_kind_snapshot=getattr(obj, "kind", "") or "",
        payment_complete_snapshot=getattr(obj, "payment_complete", None),
        payment_valid_snapshot=getattr(obj, "payment_valid", None),
        note=note or "",
    )

# Base Admin Class for common fields
class BaseAdmin(admin.ModelAdmin):
    search_fields = ()
    list_display_links = ()
    list_filter = ()
    list_editable = ()
    list_select_related = ()
    autocomplete_fields = ()


class ResultAdmin(BaseAdmin):
    list_display = ('event', 'rider','last_name',)
    list_display_links = ('event', 'rider',)
    list_select_related = ('event', 'rider')
    search_fields = ('event__name', 'rider__uci_id', 'rider__first_name', 'rider__last_name', 'last_name')
    list_filter = ('event__name',)


class EventPhotoInline(admin.TabularInline):
    model = EventPhoto
    extra = 3
    fields = ("photo", "photo_preview", "caption", "order")
    readonly_fields = ("photo_preview",)
    ordering = ("order", "id")

    @admin.display(description=_("Náhled"))
    def photo_preview(self, obj):
        if obj.pk and obj.photo:
            try:
                return format_html(
                    '<img src="{}" style="height:80px;border-radius:4px;" />',
                    obj.photo.url,
                )
            except (ValueError, OSError):
                pass
        return "-"


class EventAdmin(BaseAdmin):
    inlines = [EventPhotoInline]
    list_select_related = ('organizer',)

    class Media:
        js = ("js/admin_copy_code.js",)

    list_display = (
        'id',
        'name',
        'date',
        'organizer',
        'reg_status_colored',
        'entry_count',
        'days_to_event',
        'is_uci_race',
        'canceled',
        'eshop_pickup_enabled',
    )
    list_display_links = ('id', 'name',)
    list_editable = ('eshop_pickup_enabled',)
    search_fields = ('name', 'organizer',)
    list_filter = ('type_for_ranking', 'reg_open', 'is_uci_race', 'canceled', 'eshop_pickup_enabled', 'date')

    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path(
                "<int:event_id>/send-notification/",
                self.admin_site.admin_view(self.send_notification_view),
                name="event_event_send_notification",
            ),
        ]
        return custom + urls

    def send_notification_view(self, request, event_id):
        event = self.get_object(request, event_id)
        if event is None:
            return self._get_obj_does_not_exist_redirect(request, self.model._meta, str(event_id))

        if request.method == "POST":
            title = request.POST.get("notification_title", "").strip()
            body = request.POST.get("notification_body", "").strip()
            if not title or not body:
                messages.error(request, _("Vyplň název i text notifikace."))
            else:
                user_ids = list(
                    Entry.objects.filter(event=event, payment_complete=True)
                    .exclude(user__isnull=True)
                    .values_list("user_id", flat=True)
                    .distinct()
                )
                result = (
                    send_to_users(user_ids, title=title, body=body, path=f"/events/{event.pk}")
                    if user_ids
                    else {"success": 0}
                )
                messages.success(
                    request,
                    _("Notifikace odeslána na %(n)d zařízení.") % {"n": result.get("success", 0)},
                )
                return redirect(reverse("admin:event_event_change", args=[event.pk]))

        user_count = (
            Entry.objects.filter(event=event, payment_complete=True)
            .exclude(user__isnull=True)
            .values("user_id")
            .distinct()
            .count()
        )
        return TemplateResponse(
            request,
            "admin/event/event/send_notification.html",
            {
                "event": event,
                "user_count": user_count,
                "opts": self.model._meta,
                **self.admin_site.each_context(request),
            },
        )

    @admin.display(description=_("Push notifikace"))
    def notification_panel(self, obj):
        if not obj.pk:
            return "-"
        url = reverse("admin:event_event_send_notification", args=[obj.pk])
        user_count = (
            Entry.objects.filter(event=obj, payment_complete=True)
            .exclude(user__isnull=True)
            .values("user_id")
            .distinct()
            .count()
        )
        return mark_safe(
            '<a href="{}" class="button">{}</a>'
            '<span style="margin-left:12px;color:#64748b;">{}</span>'.format(
                url,
                _("Odeslat notifikaci"),
                _("%(n)d přihlášených uživatelů") % {"n": user_count},
            )
        )

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            _entry_count=Count("entry", distinct=True)
        )

    @admin.display(description=_("Přihlášeno"), ordering="_entry_count")
    def entry_count(self, obj):
        return obj._entry_count

    @admin.display(description=_("Status reg."), ordering="reg_open")
    def reg_status_colored(self, obj):
        if not obj.reg_open:
            return mark_safe('<span style="color: #666;">🔘 Vypnuto</span>')
        
        t = now()
        if obj.reg_open_from and t < obj.reg_open_from:
            return mark_safe('<span style="color: #d97706;">⏳ Budoucí</span>')
        if obj.reg_open_to and t > obj.reg_open_to:
            return mark_safe('<span style="color: #dc2626;">🏁 Uzavřeno</span>')
        
        return mark_safe('<span style="color: #16a34a; font-weight: bold;">✔ Aktivní</span>')

    @admin.display(description=_("Zbývá dní"))
    def days_to_event(self, obj):
        if not obj.date:
            return "-"
        diff = (obj.date - now().date()).days
        if diff < 0:
            return mark_safe(f'<span style="color: #94a3b8;">{diff}</span>')
        if diff <= 7:
            return mark_safe(f'<span style="color: #dc2626; font-weight: bold;">{diff} d.</span>')
        return f"{diff} d."

    @admin.display(description=_("Výsledky"))
    def has_results_indicator(self, obj):
        if obj.xls_results:
            return mark_safe('<span title="XLS výsledky nahrány">📊</span>')
        if obj.full_results:
            return mark_safe('<span title="Výsledky nahrány">✅</span>')
        return mark_safe('<span style="color: #cbd5e1;">-</span>')


    def get_readonly_fields(self, request, obj=None):
        # Časová razítka souborů (auto_now_add) jsou ve fieldsetech i u nového
        # závodu. Model form je editovat nesmí, takže musí být readonly vždy —
        # jinak formulář „Přidat závod" padá na FieldError (500).
        readonly_fields = self.TIMESTAMP_FIELDS
        if obj is not None:
            readonly_fields += (
                "event_control_panel",
                "notification_panel",
                "public_links",
                "results_quality_overview",
                "event_refund_summary",
                "event_checkout_audit_timeline",
            )
        return readonly_fields

    TIMESTAMP_FIELDS = (
        "proposition_created",
        "series_created",
        "bem_entries_created",
        "bem_riders_created",
        "bem_backup_uploaded",
        "bem_backup_2_uploaded",
        "full_results_uploaded",
        "html_results_uploaded",
        "fast_riders_uploaded",
        "xls_results_uploaded",
        "rem_entries_created",
        "rem_riders_created",
        "rem_results_uploaded",
        "ec_file_created",
        "ec_insurance_file_created",
        "ccf_created",
    )

    def get_fieldsets(self, request, obj=None):
        fieldsets = (
            (_("Závod"), {
                "fields": (
                    "name",
                    ("date", "double_race"),
                    ("organizer", "director"),
                    ("type_for_ranking", "system"),
                    ("reg_open", "eshop_pickup_enabled"),
                    ("eshop_pickup_location", "eshop_pickup_time"),
                    "eshop_pickup_note",
                    ("reg_open_from", "reg_open_to", "reg_cancel_to"),
                    ("pcp", "pcp_assist", "start_commissar"),
                    "classes_and_fees_like",
                    ("commission_fee", "price_of_insurance"),
                    "youtube_link",
                    "canceled",
                ),
            }),
        )
        if obj is not None:
            fieldsets += (
                (_("BMX Event Control"), {
                    "fields": ("event_control_panel",),
                }),
            )
        fieldsets += (
            (_("UCI / ČSC"), {
                "fields": (
                    ("is_uci_race", "uec_link"),
                    "uci_event_code",
                    ("uci_code_men_elite", "uci_code_women_elite"),
                    ("uci_code_men_under_23", "uci_code_women_under_23"),
                    ("uci_code_men_junior", "uci_code_women_junior"),
                    ("ccf_id", "ccf_uploaded", "ccf_created"),
                ),
                "classes": ("collapse",),
            }),
            (_("Soubory"), {
                "fields": (
                    ("proposition", "proposition_created"),
                    ("series", "series_created"),
                    ("bem_entries", "bem_entries_created"),
                    ("bem_riders_list", "bem_riders_created"),
                    ("bem_backup", "bem_backup_uploaded"),
                    ("bem_backup_2", "bem_backup_2_uploaded"),
                    ("full_results", "full_results_uploaded"),
                    ("html_results", "html_results_uploaded"),
                    ("fast_riders", "fast_riders_uploaded"),
                    ("xls_results", "xls_results_uploaded"),
                    ("rem_entries", "rem_entries_created"),
                    ("rem_riders_list", "rem_riders_created"),
                    ("rem_results", "rem_results_uploaded"),
                    ("ec_file", "ec_file_created"),
                    ("ec_insurance_file", "ec_insurance_file_created"),
                    "flexibee_export",
                ),
            }),
        )
        if obj is not None:
            fieldsets += (
                (_("Push notifikace"), {
                    "fields": ("notification_panel",),
                }),
                (_("Rychlé odkazy"), {
                    "fields": ("public_links",),
                }),
                (_("Kvalita výsledků"), {
                    "fields": ("results_quality_overview",),
                }),
                (_("Audit registrací"), {
                    "fields": ("event_refund_summary", "event_checkout_audit_timeline"),
                }),
            )
        return fieldsets

    @admin.display(description=_("Kód závodu"))
    def event_control_panel(self, obj):
        """Kód závodu a připojovací údaje pro BMX Event Control (s kopírováním)."""
        if not obj.pk:
            return _("Kód závodu se vygeneruje po prvním uložení závodu.")

        base_url = (getattr(settings, "YOUR_DOMAIN", "") or "").rstrip("/")
        server_url = f"{base_url}/api/v1/event-control/"
        entries_url = f"{base_url}{reverse('api:event-control-entries', args=[obj.event_code])}"

        organizer = obj.organizer
        if organizer is None:
            note = _(
                "Závod nemá vyplněného pořadatele — bez něj se přihlášky přes API "
                "stáhnout nedají. Doplň pořadatele a vygeneruj mu přístupové údaje "
                "v nastavení klubu."
            )
        elif organizer.event_control_enabled and organizer.event_control_username:
            note = _("Username/password pro server zadává pořadatel %(club)s (nastavení klubu → BMX Event Control).") % {
                "club": organizer.team_name,
            }
        else:
            note = _(
                "Pořadatel %(club)s ještě nemá přístupové údaje pro BMX Event Control — "
                "vygeneruj je v nastavení klubu."
            ) % {"club": organizer.team_name}

        return panel(
            [
                copy_row(_("Kód závodu"), str(obj.event_code)),
                copy_row(_("Server"), server_url),
                copy_row(_("URL přihlášek"), entries_url),
            ],
            note=note,
        )

    @admin.display(description=_("Rychlé odkazy"))
    def public_links(self, obj):
        if not obj.pk:
            return _("Odkazy budou dostupné po prvním uložení závodu.")
        links = [
            mark_safe('<a href="{}" target="_blank" rel="noopener">Veřejný detail</a>'.format(reverse("event:event-detail", args=[obj.pk]))),
            mark_safe('<a href="{}" target="_blank" rel="noopener">Výsledky</a>'.format(reverse("event:results", args=[obj.pk]))),
            mark_safe('<a href="{}" target="_blank" rel="noopener">Registrace</a>'.format(reverse("event:entry", args=[obj.pk]))),
            mark_safe('<a href="{}?event__id__exact={}" target="_blank" rel="noopener">Admin výsledky</a>'.format(reverse("admin:event_result_changelist"), obj.pk)),
        ]
        return mark_safe(
            '<div style="display:flex; gap:12px; flex-wrap:wrap;">{}</div>'.format(
                "".join(
                    f'<span style="display:inline-flex; padding:6px 10px; border:1px solid #cbd5e1; border-radius:999px;">{link}</span>'
                    for link in links
                )
            ),
        )

    @admin.display(description=_("Kontrola výsledků"))
    def results_quality_overview(self, obj):
        results = Result.objects.filter(event=obj)
        if not results.exists():
            return _("Pro tento závod zatím nejsou nahrané žádné výsledky.")

        missing_rider = results.filter(rider__isnull=True).count()
        missing_category = results.filter(Q(category__isnull=True) | Q(category="")).count()
        missing_event_type = results.filter(Q(event_type__isnull=True) | Q(event_type="")).count()
        zero_points_ranking = results.filter(
            points=0,
            event_type__in=[EventType.MCR_JEDNOTLIVCU, EventType.CESKY_POHAR, EventType.CESKA_LIGA, EventType.MORAVSKA_LIGA, EventType.VOLNY_ZAVOD],
        ).count()
        marked_zero_points = results.filter(points=0).filter(Q(marked_20=True) | Q(marked_24=True)).count()

        return mark_safe(
            (
                "<div>"
                "<p><strong>{}</strong> {}</p>"
                "<p><strong>{}</strong> {}</p>"
                "<p><strong>{}</strong> {}</p>"
                "<p><strong>{}</strong> {}</p>"
                "<p><strong>{}</strong> {}</p>"
                "</div>"
            ).format(
                _("Výsledků celkem:"),
                results.count(),
                _("Bez navázaného jezdce:"),
                missing_rider,
                _("Bez kategorie:"),
                missing_category,
                _("Bez typu závodu:"),
                missing_event_type,
                _("Bodovaných závodních řádků s 0 body:"),
                zero_points_ranking + marked_zero_points,
            )
        )

    @admin.display(description=_("Souhrn refundů"))
    def event_refund_summary(self, obj):
        refunds = CreditTransaction.objects.filter(
            kind=CreditTransaction.Kind.CHECKOUT_REFUND,
            source_entry__event=obj,
        )
        refund_count = refunds.count()
        refund_total = sum(refund.amount for refund in refunds)
        checkout_entries = Entry.objects.filter(event=obj, checkout=True).count()

        return mark_safe(
            (
                "<div>"
                "<p><strong>{}</strong> {}</p>"
                "<p><strong>{}</strong> {} Kč</p>"
                "<p><strong>{}</strong> {}</p>"
                "</div>"
            ).format(
                _("Počet refundů:"),
                refund_count,
                _("Celkem vráceno:"),
                refund_total,
                _("Registrace s checkout:"),
                checkout_entries,
            )
        )

    @admin.display(description=_("Timeline checkoutu"))
    def event_checkout_audit_timeline(self, obj):
        audit_logs = list(
            EntryAuditLog.objects.filter(entry__event=obj)
            .select_related("actor")
            .order_by("-created_at")[:20]
        )
        if not audit_logs:
            return _("Zatím nejsou k dispozici žádné auditní záznamy pro tento závod.")

        rows = []
        for log in audit_logs:
            actor = str(log.actor) if log.actor else "-"
            rows.append(
                f"<tr>"
                f"<td style='padding:8px 12px;'>{log.created_at:%d.%m.%Y %H:%M}</td>"
                f"<td style='padding:8px 12px;'>{escape(log.rider_name_snapshot or '-')}</td>"
                f"<td style='padding:8px 12px;'>{escape(log.get_action_display())}</td>"
                f"<td style='padding:8px 12px;'>{escape(log.source or '-')}</td>"
                f"<td style='padding:8px 12px;'>{'Ano' if log.old_checkout else 'Ne'} → {'Ano' if log.new_checkout else 'Ne'}</td>"
                f"<td style='padding:8px 12px;'>{escape(actor)}</td>"
                f"<td style='padding:8px 12px;'>{escape(log.note or '-')}</td>"
                f"</tr>"
            )

        table = (
            "<table style='width:100%; border-collapse:collapse;'>"
            "<thead>"
            "<tr>"
            f"<th style='text-align:left; padding:8px 12px;'>{_('Kdy')}</th>"
            f"<th style='text-align:left; padding:8px 12px;'>{_('Jezdec')}</th>"
            f"<th style='text-align:left; padding:8px 12px;'>{_('Akce')}</th>"
            f"<th style='text-align:left; padding:8px 12px;'>{_('Zdroj')}</th>"
            f"<th style='text-align:left; padding:8px 12px;'>{_('Stav')}</th>"
            f"<th style='text-align:left; padding:8px 12px;'>{_('Uživatel')}</th>"
            f"<th style='text-align:left; padding:8px 12px;'>{_('Poznámka')}</th>"
            "</tr>"
            "</thead>"
            "<tbody>"
            + "".join(rows) +
            "</tbody>"
            "</table>"
        )
        return mark_safe(table)


class EntryClassesAdmin(BaseAdmin):
    fieldsets = (
        ('Název závodu', {
            "fields": ('event_name',),
        }),
        ('Kategorie příchozí', {
            "fields": (('beginners_1', 'beginners_2', 'beginners_3', 'beginners_4')),
        }),
        ('Kategorie muži', {
            "fields": (('boys_6', 'boys_7'), ('boys_8', 'boys_9'), ('boys_10', 'boys_11'),
                        ('boys_12', 'boys_13'), ('boys_14', 'boys_15'), ('boys_16', 'men_17_24'), ('men_25_29', 'men_30_34'),
                        ('men_35_over', 'men_junior'), ('men_u23', 'men_elite')),
        }),
        ('Kategorie ženy', {
            "fields": (('girls_6', 'girls_7'), ('girls_8', 'girls_9'), ('girls_10', 'girls_11'),
                        ('girls_12', 'girls_13'), ('girls_14', 'girls_15'), ('girls_16', 'women_17_24'), ('women_25_over', 'women_junior'), ('women_u23', 'women_elite')),
        }),
        ('Kategorie Cruiser', {
            'fields': (('cr_boys_12_and_under', 'cr_boys_13_14'), ('cr_boys_15_16', 'cr_men_17_24'),
                        ('cr_men_25_29', 'cr_men_30_34'), ('cr_men_35_39', 'cr_men_40_44'), ('cr_men_45_49', 'cr_men_50_and_over'),
                        ('cr_girls_12_and_under', 'cr_girls_13_16'), ('cr_women_17_29', 'cr_women_30_39'), ('cr_women_40_and_over',)),
        }),
        ('Startovné Příchozí', {
            "fields": ('beginners_1_fee', 'beginners_2_fee', 'beginners_3_fee', 'beginners_4_fee'),
        }),
        ('Startovné muži', {
            "fields": (('boys_6_fee', 'boys_7_fee', 'boys_8_fee', 'boys_9_fee'), ('boys_10_fee', 'boys_11_fee', 'boys_12_fee', 'boys_13_fee'), ('boys_14_fee', 'boys_15_fee', 'boys_16_fee', 'men_17_24_fee'), ('men_25_29_fee', 'men_30_34_fee',
                        'men_35_over_fee', 'men_junior_fee'), ('men_u23_fee', 'men_elite_fee')),
        }),
        ('Startovné ženy', {
            'fields': (('girls_6_fee', 'girls_7_fee', 'girls_8_fee', 'girls_9_fee'), ('girls_10_fee', 'girls_11_fee', 'girls_12_fee', 'girls_13_fee'), ('girls_14_fee', 'girls_15_fee', 'girls_16_fee', 'women_17_24_fee'), ('women_25_over_fee', 'women_junior_fee', 'women_u23_fee', 'women_elite_fee'),),
        }),
        ('Startovné Cruiser', {
            'fields': (('cr_boys_12_and_under_fee', 'cr_boys_13_14_fee', 'cr_boys_15_16_fee', 'cr_men_17_24_fee'),
                        ('cr_men_25_29_fee', 'cr_men_30_34_fee', 'cr_men_35_39_fee', 'cr_men_40_44_fee'), ('cr_men_45_49_fee', 'cr_men_50_and_over_fee'),
                        ('cr_girls_12_and_under_fee', 'cr_girls_13_16_fee', 'cr_women_17_29_fee', 'cr_women_30_39_fee'), ('cr_women_40_and_over_fee',)),
        }),
    )


class EntryAdmin(BaseAdmin):
    list_display = ('rider', 'event', 'transaction_date', 'payment_complete', 'user', 'checkout', 'checkout_refund_link')
    list_display_links = ('rider',)
    search_fields = ('rider__last_name', 'event__name', 'user__last_name',)
    list_filter = ('payment_complete', 'event',)
    autocomplete_fields = ('rider', 'event', 'user')
    list_select_related = ('rider', 'event', 'user')
    actions = ("mark_checkout_with_refund", "unmark_checkout_and_remove_refund")
    action_confirmation_template = "admin/event/entry/checkout_action_confirmation.html"

    def get_readonly_fields(self, request, obj=None):
        readonly_fields = ("checkout", "transaction_date")
        if obj is not None:
            readonly_fields += ("checkout_refund_summary", "checkout_audit_timeline")
        return readonly_fields

    def get_fieldsets(self, request, obj=None):
        fieldsets = (
            (_("Registrace"), {
                "fields": (
                    ("event", "rider", "user"),
                    ("payment_complete", "checkout"),
                    ("is_beginner", "is_20", "is_24"),
                    ("class_beginner", "class_20", "class_24"),
                    ("fee_beginner", "fee_20", "fee_24"),
                    ("transaction_id", "transaction_date"),
                    ("customer_name", "customer_email"),
                ),
            }),
        )
        if obj is not None:
            fieldsets += (
                (_("Audit a refund"), {
                    "fields": ("checkout_refund_summary", "checkout_audit_timeline"),
                }),
            )
        return fieldsets

    def save_model(self, request, obj, form, change):
        previous_checkout = None
        if change and obj.pk:
            previous_checkout = Entry.objects.filter(pk=obj.pk).values_list("checkout", flat=True).first()

        super().save_model(request, obj, form, change)

        if previous_checkout is not None and previous_checkout != obj.checkout:
            audit_logger.info(
                "entry_checkout_changed_by_admin admin_user_id=%s entry_id=%s user_id=%s event_id=%s old_checkout=%s new_checkout=%s",
                request.user.id,
                obj.pk,
                obj.user_id,
                obj.event_id,
                previous_checkout,
                obj.checkout,
            )

    def _render_checkout_action_confirmation(self, request, queryset, *, checkout, action_name, title, note):
        context = {
            **self.admin_site.each_context(request),
            "title": title,
            "entries": queryset,
            "action_name": action_name,
            "action_checkbox_name": ACTION_CHECKBOX_NAME,
            "checkout_target": checkout,
            "note": note,
            "opts": self.model._meta,
        }
        return TemplateResponse(request, self.action_confirmation_template, context)

    def _apply_checkout_action(self, request, queryset, *, checkout, note):
        updated = 0
        skipped = 0
        for entry in queryset.select_related("user", "event", "rider"):
            try:
                if apply_entry_checkout(
                    entry,
                    checkout=checkout,
                    actor=request.user,
                    source="admin_action",
                    note=note,
                ):
                    updated += 1
            except ValidationError:
                skipped += 1
        return updated, skipped

    @admin.action(description=_("Zapnout checkout a vrátit startovné"))
    def mark_checkout_with_refund(self, request, queryset):
        note = "Bulk admin action: mark checkout with refund"
        if request.POST.get("apply") != "yes":
            return self._render_checkout_action_confirmation(
                request,
                queryset,
                checkout=True,
                action_name="mark_checkout_with_refund",
                title=_("Potvrzení vrácení startovného"),
                note=note,
            )
        updated, skipped = self._apply_checkout_action(request, queryset, checkout=True, note=note)
        self.message_user(
            request,
            _("Checkout byl zapnut u %(count)s registrací.") % {"count": updated},
            level=messages.SUCCESS,
        )
        if skipped:
            self.message_user(
                request,
                _("%(count)s registrací bylo přeskočeno kvůli nevalidnímu stavu.") % {"count": skipped},
                level=messages.WARNING,
            )

    @admin.action(description=_("Vypnout checkout a smazat vratku startovného"))
    def unmark_checkout_and_remove_refund(self, request, queryset):
        note = "Bulk admin action: unmark checkout and remove refund"
        if request.POST.get("apply") != "yes":
            return self._render_checkout_action_confirmation(
                request,
                queryset,
                checkout=False,
                action_name="unmark_checkout_and_remove_refund",
                title=_("Potvrzení zrušení vratky startovného"),
                note=note,
            )
        updated, skipped = self._apply_checkout_action(request, queryset, checkout=False, note=note)
        self.message_user(
            request,
            _("Checkout byl vypnut u %(count)s registrací.") % {"count": updated},
            level=messages.SUCCESS,
        )
        if skipped:
            self.message_user(
                request,
                _("%(count)s registrací bylo přeskočeno kvůli nevalidnímu stavu.") % {"count": skipped},
                level=messages.WARNING,
            )

    @admin.display(description=_("Vratka kreditu"))
    def checkout_refund_link(self, obj):
        refund = obj.credit_transactions.filter(kind=CreditTransaction.Kind.CHECKOUT_REFUND).first()
        if not refund:
            return "-"
        try:
            url = reverse("admin:event_credittransaction_change", args=[refund.pk])
        except NoReverseMatch:
            return refund.payment_intent or "Vratka"
        return mark_safe(f'<a href="{url}">{refund.amount} Kč</a>')

    @admin.display(description=_("Souhrn refundu"))
    def checkout_refund_summary(self, obj):
        refund = obj.credit_transactions.filter(kind=CreditTransaction.Kind.CHECKOUT_REFUND).first()
        if not refund:
            return _("Pro tuto registraci není vytvořená žádná refund transakce.")

        try:
            refund_url = reverse("admin:event_credittransaction_change", args=[refund.pk])
            refund_link = mark_safe(f'<a href="{refund_url}">#{refund.pk}</a>')
        except NoReverseMatch:
            refund_link = f"#{refund.pk}"

        event_name = obj.event.name if obj.event else "-"
        return mark_safe(
            (
                "<div>"
                "<p><strong>{}</strong> {} Kč</p>"
                "<p><strong>{}</strong> {}</p>"
                "<p><strong>{}</strong> {}</p>"
                "<p><strong>{}</strong> {}</p>"
                "<p><strong>{}</strong> {}</p>"
                "</div>"
            ).format(
                _("Částka:"),
                refund.amount,
                _("Transakce:"),
                refund_link,
                _("Intent:"),
                escape(refund.payment_intent or "-"),
                _("Dokončeno:"),
                _("Ano") if refund.payment_complete else _("Ne"),
                _("Závod:"),
                escape(event_name),
            )
        )

    @admin.display(description=_("Audit checkoutu"))
    def checkout_audit_timeline(self, obj):
        audit_logs = list(
            obj.audit_logs.select_related("actor").order_by("-created_at")[:12]
        )
        if not audit_logs:
            return _("Zatím nejsou k dispozici žádné auditní záznamy.")

        rows = []
        for log in audit_logs:
            actor = str(log.actor) if log.actor else "-"
            rows.append(
                f"<tr>"
                f"<td style='padding:8px 12px;'>{log.created_at:%d.%m.%Y %H:%M}</td>"
                f"<td style='padding:8px 12px;'>{log.get_action_display()}</td>"
                f"<td style='padding:8px 12px;'>{log.source}</td>"
                f"<td style='padding:8px 12px;'>{'Ano' if log.old_checkout else 'Ne'} → {'Ano' if log.new_checkout else 'Ne'}</td>"
                f"<td style='padding:8px 12px;'>{actor}</td>"
                f"<td style='padding:8px 12px;'>{log.note or '-'}</td>"
                f"</tr>"
            )

        table = (
            "<table style='width:100%; border-collapse:collapse;'>"
            "<thead>"
            "<tr>"
            f"<th style='text-align:left; padding:8px 12px;'>{_('Kdy')}</th>"
            f"<th style='text-align:left; padding:8px 12px;'>{_('Akce')}</th>"
            f"<th style='text-align:left; padding:8px 12px;'>{_('Zdroj')}</th>"
            f"<th style='text-align:left; padding:8px 12px;'>{_('Stav')}</th>"
            f"<th style='text-align:left; padding:8px 12px;'>{_('Uživatel')}</th>"
            f"<th style='text-align:left; padding:8px 12px;'>{_('Poznámka')}</th>"
            "</tr>"
            "</thead>"
            "<tbody>"
            + "".join(rows) +
            "</tbody>"
            "</table>"
        )
        return mark_safe(table)


class EntryForeignAdmin(BaseAdmin):
    list_display = (
        'last_name',
        'first_name',
        'uci_id',
        'event',
        'entry_category',
        'plate',
        'nationality',
        'payment_complete',
        'checkout',
        'stripe_refund_badge',
        'transaction_date',
        'czech_rider_link',
        'foreign_rider_link',
    )
    list_display_links = ('last_name', 'first_name')
    search_fields = (
        'last_name',
        'first_name',
        'uci_id',
        'event__name',
        'nationality',
        'plate',
        'customer_email',
        'transponder_20',
        'transponder_24',
        'rider__last_name',
        'rider__first_name',
    )
    list_filter = ('payment_complete', 'checkout', 'event', 'nationality', 'is_20', 'is_24', 'is_elite')
    list_editable = ('checkout',)
    autocomplete_fields = ('event', 'rider')
    list_select_related = ('event', 'rider')
    readonly_fields = (
        'transaction_id', 'transaction_date', 'date_of_payment',
        'foreign_rider_link', 'czech_rider_link', 'stripe_refund_badge',
    )
    ordering = ('-transaction_date', 'last_name', 'first_name')

    fieldsets = (
        ('Závod a platba', {
            'fields': (
                'event',
                'transaction_id',
                ('payment_complete', 'checkout'),
                'stripe_refund_badge',
                ('transaction_date', 'date_of_payment'),
                'customer_email',
                'customer_name',
            ),
        }),
        ('Jezdec', {
            'fields': (
                ('first_name', 'last_name'),
                ('uci_id', 'date_of_birth'),
                ('gender', 'nationality'),
                ('plate', 'club'),
                'rider',
                'czech_rider_link',
                'foreign_rider_link',
            ),
        }),
        ('Kategorie a transpondéry', {
            'fields': (
                ('is_20', 'is_24', 'is_elite'),
                ('class_20', 'class_24'),
                ('fee_20', 'fee_24'),
                ('transponder', 'transponder_20', 'transponder_24'),
            ),
        }),
    )

    def get_readonly_fields(self, request, obj=None):
        base = list(self.readonly_fields)
        if obj and obj.stripe_refund_id:
            base.append('checkout')
        return tuple(base)

    @admin.display(description='Stripe refund')
    def stripe_refund_badge(self, obj):
        if not obj or not obj.pk:
            return '—'
        if obj.stripe_refund_id:
            return format_html(
                '<span style="display:inline-flex;padding:3px 8px;border-radius:999px;'
                'background:#dcfce7;color:#166534;font-size:0.75rem;font-weight:600;">'
                '✔ {}</span>',
                obj.stripe_refund_id,
            )
        if obj.checkout and obj.payment_complete:
            return format_html(
                '<span style="display:inline-flex;padding:3px 8px;border-radius:999px;'
                'background:#fef3c7;color:#92400e;font-size:0.75rem;font-weight:600;">'
                '⏳ {}</span>',
                _('čeká'),
            )
        return '—'

    def save_model(self, request, obj, form, change):
        if change and 'checkout' in form.changed_data and obj.stripe_refund_id:
            self.message_user(
                request,
                _("Checkout nelze změnit — Stripe refund byl již vydán (%(refund_id)s).") % {
                    "refund_id": obj.stripe_refund_id
                },
                level=messages.WARNING,
            )
            obj.checkout = not obj.checkout
            return
        super().save_model(request, obj, form, change)

    @admin.display(description='Kategorie')
    def entry_category(self, obj):
        if obj.is_20:
            return obj.class_20 or '20"'
        if obj.is_24:
            return obj.class_24 or '24"'
        return '-'

    @admin.display(description='Český jezdec')
    def czech_rider_link(self, obj):
        if not obj.rider_id:
            return mark_safe('<span style="color:#94a3b8;">—</span>')
        try:
            url = reverse('admin:rider_rider_change', args=[obj.rider_id])
        except NoReverseMatch:
            return str(obj.rider)
        return format_html('<a href="{}" style="color:#16a34a; font-weight:bold;">✔ {}</a>', url, obj.rider)

    @admin.display(description='Zahraniční jezdec')
    def foreign_rider_link(self, obj):
        if not obj.uci_id:
            return "Bez UCI ID"
        normalized_uci_id = normalize_uci_id(obj.uci_id)
        if not normalized_uci_id:
            return "Nenalezen"
        try:
            foreign_rider = ForeignRider.objects.get(uci_id=int(normalized_uci_id))
        except (ForeignRider.DoesNotExist, ValidationError, ValueError):
            return "Nenalezen"
        except MultipleObjectsReturned:
            return "Duplicitní jezdec"

        try:
            url = reverse('admin:rider_foreignrider_change', args=[foreign_rider.pk])
        except NoReverseMatch:
            return "Detail nedostupný"
        return mark_safe(f'<a href="{url}">Otevřít jezdce</a>')


class CreditTransactionAdmin(BaseAdmin):
    list_display = ('user', 'amount', 'kind', 'source_entry', 'payment_intent', 'payment_complete', 'transaction_date',)
    list_display_links = ('user',)
    search_fields = ('user__last_name', 'transaction_date', 'payment_intent', 'source_entry__event__name', 'source_entry__rider__last_name')
    list_filter = ('transaction_date', 'kind', 'payment_complete')
    autocomplete_fields = ('user', 'source_entry')
    list_select_related = ('user', 'source_entry__event', 'source_entry__rider')

    def _is_automatic_checkout_refund(self, obj):
        return bool(
            obj
            and obj.pk
            and obj.kind == CreditTransaction.Kind.CHECKOUT_REFUND
            and obj.source_entry_id
        )

    def get_readonly_fields(self, request, obj=None):
        if self._is_automatic_checkout_refund(obj):
            return tuple(field.name for field in self.model._meta.fields)
        return ()

    def has_delete_permission(self, request, obj=None):
        if self._is_automatic_checkout_refund(obj):
            return False
        return super().has_delete_permission(request, obj=obj)

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        obj = None
        if object_id:
            obj = self.get_object(request, object_id)
        if request.method == "POST" and self._is_automatic_checkout_refund(obj):
            self.message_user(
                request,
                _("Automatickou checkout refund transakci nelze ručně upravovat."),
                level=messages.WARNING,
            )
            return HttpResponseRedirect(request.path)
        return super().changeform_view(request, object_id, form_url, extra_context)

    def save_model(self, request, obj, form, change):
        note = ""
        action = FinanceAuditLog.Action.CREATED
        if change:
            action = FinanceAuditLog.Action.UPDATED
            note = ", ".join(form.changed_data) if getattr(form, "changed_data", None) else ""

        super().save_model(request, obj, form, change)
        create_finance_audit_log(
            actor=request.user,
            action=action,
            source="admin_credit_transaction",
            target_model="CreditTransaction",
            obj=obj,
            note=note,
        )

    def delete_model(self, request, obj):
        deleted_pk = obj.pk
        create_finance_audit_log(
            actor=request.user,
            action=FinanceAuditLog.Action.DELETED,
            source="admin_credit_transaction",
            target_model="CreditTransaction",
            obj=obj,
            note=obj.payment_intent or "",
        )
        super().delete_model(request, obj)
        obj.pk = deleted_pk


class EntryAuditLogAdmin(BaseAdmin):
    list_display = ("created_at", "action", "source", "entry_id_snapshot", "event_name_snapshot", "rider_name_snapshot", "old_checkout", "new_checkout", "actor")
    list_display_links = ("created_at",)
    search_fields = ("event_name_snapshot", "rider_name_snapshot", "note", "source")
    list_filter = ("action", "source", "new_checkout", "old_checkout")
    list_select_related = ("actor",)
    # <select> se všemi ~35k přihláškami by renderoval desítky tisíc dotazů.
    raw_id_fields = ("entry", "actor")


class FinanceAuditLogAdmin(BaseAdmin):
    list_display = ("created_at", "action", "target_model", "target_object_id", "target_user_id_snapshot", "amount_snapshot", "transaction_kind_snapshot", "actor")
    list_display_links = ("created_at",)
    search_fields = ("target_model", "note", "transaction_kind_snapshot")
    list_filter = ("action", "target_model", "source")
    list_select_related = ("actor",)



class DebetTransactionAdmin(BaseAdmin):
    list_display = ('user', 'entry', 'amount', 'transaction_date',)
    list_display_links = ('user',)
    search_fields = ('user__last_name', 'transaction_date')
    list_filter = ('transaction_date',)
    list_select_related = ('user', 'entry__event', 'entry__rider')
    raw_id_fields = ('entry',)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "entry":
            two_months_ago = now().date() - timedelta(days=60)
            kwargs["queryset"] = Entry.objects.filter(created__gte=two_months_ago)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        note = ""
        action = FinanceAuditLog.Action.CREATED
        if change:
            action = FinanceAuditLog.Action.UPDATED
            note = ", ".join(form.changed_data) if getattr(form, "changed_data", None) else ""

        super().save_model(request, obj, form, change)
        create_finance_audit_log(
            actor=request.user,
            action=action,
            source="admin_debet_transaction",
            target_model="DebetTransaction",
            obj=obj,
            note=note,
        )

    def delete_model(self, request, obj):
        deleted_pk = obj.pk
        create_finance_audit_log(
            actor=request.user,
            action=FinanceAuditLog.Action.DELETED,
            source="admin_debet_transaction",
            target_model="DebetTransaction",
            obj=obj,
            note=str(obj.entry) if obj.entry else "",
        )
        super().delete_model(request, obj)
        obj.pk = deleted_pk

class StripeFeeAdmin(BaseAdmin):
    list_display = ('date', 'fee',)
    list_display_links = ('date',)


class EventControlSyncLogAdmin(BaseAdmin):
    """Historie synchronizací s centrální databází Event Control Admin (jen ke čtení)."""

    list_display = ('started', 'entity', 'direction', 'source', 'succeeded', 'received', 'matched', 'created', 'conflicts', 'skipped', 'dry_run')
    list_filter = ('entity', 'direction', 'succeeded', 'dry_run')
    date_hierarchy = 'started'
    readonly_fields = tuple(field.name for field in EventControlSyncLog._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class EventPropositionAdmin(BaseAdmin):
    list_display = ('event', 'is_published', 'updated', 'updated_by')
    list_display_links = ('event',)
    search_fields = ('event__name', 'event__organizer__team_name', 'contact_name', 'contact_email')
    list_filter = ('is_published', 'event__organizer')
    autocomplete_fields = ('event', 'created_by', 'updated_by')
    list_select_related = ('event', 'event__organizer', 'updated_by')


# Registering models
admin.site.register(Event, EventAdmin)
admin.site.register(Result, ResultAdmin)
admin.site.register(EntryClasses, EntryClassesAdmin)
admin.site.register(Entry, EntryAdmin)
admin.site.register(EntryForeign, EntryForeignAdmin)
admin.site.register(SeasonSettings)
admin.site.register(CreditTransaction, CreditTransactionAdmin)
admin.site.register(FinanceAuditLog, FinanceAuditLogAdmin)
admin.site.register(DebetTransaction, DebetTransactionAdmin)
admin.site.register(StripeFee, StripeFeeAdmin)
admin.site.register(EventProposition, EventPropositionAdmin)
admin.site.register(EntryAuditLog, EntryAuditLogAdmin)
admin.site.register(EventControlSyncLog, EventControlSyncLogAdmin)
