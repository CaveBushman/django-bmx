from django import forms
from django.contrib import admin, messages
from django.utils import timezone
from django_ckeditor_5.widgets import CKEditor5Widget

from .models import News, Tag, Downloads, DocumentTag


class NewsAdminForm(forms.ModelForm):
    RICH_TEXT_FIELDS = ("perex", "content")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name in self.RICH_TEXT_FIELDS:
            self.fields[field_name].widget = CKEditor5Widget(config_name="news_content")

    class Meta:
        model = News
        fields = "__all__"


class DownloadsAdminForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["description"].widget = CKEditor5Widget(config_name="news_content")

    class Meta:
        model = Downloads
        fields = "__all__"

class ScheduledFilter(admin.SimpleListFilter):
    title = "naplánované zveřejnění"
    parameter_name = "scheduled"

    def lookups(self, request, model_admin):
        return (("yes", "Čeká na zveřejnění"), ("no", "Bez čekání"))

    def queryset(self, request, queryset):
        now = timezone.now()
        if self.value() == "yes":
            return queryset.filter(published=True, publish_at__gt=now)
        if self.value() == "no":
            return queryset.exclude(published=True, publish_at__gt=now)
        return queryset


class NewsAdmin(admin.ModelAdmin):
    form = NewsAdminForm

    list_display = ('title', 'on_homepage', 'published', 'publication_status', 'publish_in_app', 'published_audio', "view_count")
    list_display_links = ('title',)
    list_editable = ('on_homepage', 'published', 'publish_in_app', 'published_audio')
    search_fields = ('title', 'perex', 'content')
    list_filter = ('on_homepage', 'published', ScheduledFilter, 'publish_in_app', 'published_audio', 'created_date')
    prepopulated_fields = {'slug': ('title',)}
    readonly_fields = ('created_date', 'view_count')
    exclude = ('time_to_read',)
    actions = ('send_push_notification_action',)

    @admin.display(description="Stav", ordering="publish_at")
    def publication_status(self, obj):
        if not obj.published:
            return "Koncept"
        if obj.is_scheduled:
            return f"Naplánováno na {timezone.localtime(obj.publish_at):%-d. %-m. %Y %H:%M}"
        return "Zveřejněno"

    @admin.action(description="Poslat push notifikaci do mobilní aplikace")
    def send_push_notification_action(self, request, queryset):
        from accounts.push_notifications import send_to_all_users
        sent = 0
        skipped = 0
        for article in queryset:
            if not article.is_visible or not article.publish_in_app:
                skipped += 1
                continue
            slug = article.slug or str(article.pk)
            result = send_to_all_users(
                title=article.title or "Nový článek",
                body="Přečti si nejnovější zprávy z Czech BMX.",
                path=f"/news/{slug}",
            )
            sent += result.get("success", 0)
        if sent:
            self.message_user(
                request,
                f"Push notifikace odeslána: {sent} zařízení úspěšně.",
                level=messages.SUCCESS,
            )
        if skipped:
            self.message_user(
                request,
                f"{skipped} článků přeskočeno (nezveřejněno, naplánováno nebo nevybráno pro app).",
                level=messages.WARNING,
            )


admin.site.register(News, NewsAdmin)
admin.site.register(Tag)

class DownloadsAdmin(admin.ModelAdmin):
    form = DownloadsAdminForm
    list_display = ('title', 'published', 'downloads_count')
    list_display_links= ('title',)
    search_fields = ('title',)
    list_editable =('published',)

admin.site.register(Downloads, DownloadsAdmin)
admin.site.register(DocumentTag)
