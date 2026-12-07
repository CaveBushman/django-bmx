from datetime import date, timedelta
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import zipfile
from unittest.mock import patch

import pikepdf
import requests
from django.conf import settings
from django.core.management import call_command
from django.contrib import admin
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_ckeditor_5.widgets import CKEditor5Widget
from openpyxl import Workbook, load_workbook
from PIL import Image
from commissar.models import Commissar
from reportlab.pdfgen import canvas

from club.models import Club, McrClubTeam, McrClubTeamMember
from event.forms import EventPropositionForm
from event.admin import CreditTransactionAdmin, DebetTransactionAdmin, EntryForeignAdmin
from event.credit import recalculate_all_balances
from event.models import CreditTransaction, DebetTransaction, Entry, EntryAuditLog, EntryClasses, EntryForeign, Event, EventPhoto, EventProposition, EventType, FinanceAuditLog, SeasonSettings, RaceRun, Result
from event.func import RemResultsFileError, SetResults, validate_rem_results_bytes
from event.entry import REMRiders
from event.services.race_run_import import RaceRunImportService, _extract_tables
from event.services.rem_tsv_import import RemTsvRaceRunImportService
from event.services.unpaid_moto_report import build_unpaid_moto_report
from event.services.uci_export import build_uci_export_rows, generate_uci_export_zip
from event.services.checkout_refunds import apply_entry_checkout
from event.services.payments import (
    enrich_cart_entries,
    get_recent_pending_entries,
    remove_conflicting_cart_entries,
)
from event.views.entry_helpers import (
    build_public_entry_rows,
    enrich_foreign_summary_rows,
    foreign_summary_session_key,
    sync_paid_foreign_riders,
    validate_foreign_summary_payload,
)
from accounts.models import Account
from rider.models import Rider
from rider.models import ForeignRider
from event.services.event_control_sync import (
    club_payload,
    pull_from_event_control_admin,
    rider_payload,
    sync_clubs,
    sync_riders,
)
from rider.rider import RiderQualifyToCNThread, should_recount_cn_qualification_for_event


User = get_user_model()


# Testovací závody jsou „dnes + N dní“; bez pevného data přechodu na BIKODY
# by po WEB_REGISTRATION_END_DATE přihláška odkazovala na bikody.com.
@override_settings(WEB_REGISTRATION_END_DATE="2999-01-01")
class EventEntryWorkflowTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            first_name="Entry",
            last_name="Tester",
            username="entry_tester",
            email="entry_tester@example.com",
            password="StrongPass123!",
        )
        self.user.is_active = True
        self.user.save()

        self.club = Club.objects.create(team_name="Test Club")
        self.entry_classes = EntryClasses.objects.create(
            event_name="Test classes",
            beginners_1="Beginners 1",
            beginners_2="Beginners 2",
            beginners_3="Beginners 3",
            beginners_4="Beginners 4",
            boys_6="Boys 6",
            girls_6="Girls 6",
            cr_boys_12_and_under="Boys 12 and under",
        )
        self.event = Event.objects.create(
            name="Test race",
            date=date.today() + timedelta(days=30),
            organizer=self.club,
            classes_and_fees_like=self.entry_classes,
            reg_open=True,
            reg_open_from=timezone.now() - timedelta(days=1),
            reg_open_to=timezone.now() + timedelta(days=1),
            type_for_ranking="Volný závod",
        )
        self.rider = Rider.objects.create(
            uci_id=12345678901,
            first_name="Rider",
            last_name="Test",
            gender="Muž",
            date_of_birth=date(2018, 1, 1),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            class_20="Boys 6",
            class_24="Boys 12 and under",
            class_beginner="Beginners 1",
        )

    def test_entry_page_loads_for_logged_in_user(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("event:entry", kwargs={"pk": self.event.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["event"].pk, self.event.pk)
        self.assertContains(response, "Přihlášení na závody")

    def test_entry_page_loads_without_season_settings(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("event:entry", kwargs={"pk": self.event.pk}))

        self.assertEqual(response.status_code, 200)

    def test_mcr_entry_rejects_unqualified_rider_for_20_and_24(self):
        self.client.force_login(self.user)
        SeasonSettings.objects.create(year=date.today().year, qualify_to_cn=2)
        self.event.type_for_ranking = "Mistrovství ČR jednotlivců"
        self.event.save(update_fields=["type_for_ranking"])

        response = self.client.post(
            reverse("event:entry", kwargs={"pk": self.event.pk}),
            {
                "btn_add": "1",
                "checkbox_20": str(self.rider.uci_id),
                "checkbox_24": str(self.rider.uci_id),
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, reverse("event:events"))
        self.assertFalse(
            Entry.objects.filter(event=self.event, rider=self.rider, is_20=True).exists()
        )
        self.assertFalse(
            Entry.objects.filter(event=self.event, rider=self.rider, is_24=True).exists()
        )

    def test_mcr_entry_allows_rider_with_wild_card_for_20_and_24(self):
        self.client.force_login(self.user)
        SeasonSettings.objects.create(year=date.today().year, qualify_to_cn=2)
        self.event.type_for_ranking = "Mistrovství ČR jednotlivců"
        self.event.save(update_fields=["type_for_ranking"])
        self.rider.mcr_wild_card_20 = True
        self.rider.mcr_wild_card_24 = True
        self.rider.save(update_fields=["mcr_wild_card_20", "mcr_wild_card_24"])

        response = self.client.post(
            reverse("event:entry", kwargs={"pk": self.event.pk}),
            {
                "btn_add": "1",
                "checkbox_20": str(self.rider.uci_id),
                "checkbox_24": str(self.rider.uci_id),
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, reverse("event:events"))
        self.assertTrue(
            Entry.objects.filter(event=self.event, rider=self.rider, is_20=True).exists()
        )
        self.assertTrue(
            Entry.objects.filter(event=self.event, rider=self.rider, is_24=True).exists()
        )

    def test_entry_rejects_elite_rider_for_24_category(self):
        self.client.force_login(self.user)
        self.rider.is_elite = True
        self.rider.save(update_fields=["is_elite"])

        response = self.client.post(
            reverse("event:entry", kwargs={"pk": self.event.pk}),
            {
                "btn_add": "1",
                "checkbox_24": str(self.rider.uci_id),
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, reverse("event:events"))
        self.assertFalse(
            Entry.objects.filter(event=self.event, rider=self.rider, is_24=True).exists()
        )

    def test_historical_czech_cup_does_not_recount_current_year_cn_qualification(self):
        previous_year = date.today().year - 1
        SeasonSettings.objects.create(year=previous_year, qualify_to_cn=1)

        old_championship = Event.objects.create(
            name="Old championship",
            date=date(previous_year, 9, 1),
            organizer=self.club,
            type_for_ranking="Mistrovství ČR jednotlivců",
        )
        old_cup = Event.objects.create(
            name="Old cup",
            date=date(previous_year, 5, 1),
            organizer=self.club,
            type_for_ranking="Český pohár",
        )

        self.rider.is_qualify_to_cn_20 = True
        self.rider.is_qualify_to_cn_24 = False
        self.rider.save(update_fields=["is_qualify_to_cn_20", "is_qualify_to_cn_24"])

        self.assertFalse(should_recount_cn_qualification_for_event(old_cup))

        RiderQualifyToCNThread(year=previous_year).run()

        self.rider.refresh_from_db()
        self.assertTrue(self.rider.is_qualify_to_cn_20)
        self.assertFalse(self.rider.is_qualify_to_cn_24)

    def test_qualify_to_cn_based_on_results_not_entries(self):
        """Jezdec bez online přihlášek (Entry) se kvalifikuje na MČR přes výsledky (Result)."""
        current_year = date.today().year
        SeasonSettings.objects.create(year=current_year, qualify_to_cn=2)

        championship = Event.objects.create(
            name="MČR",
            date=date(current_year, 9, 1),
            organizer=self.club,
            type_for_ranking="Mistrovství ČR jednotlivců",
        )
        cup1 = Event.objects.create(
            name="ČP 1",
            date=date(current_year, 4, 1),
            organizer=self.club,
            type_for_ranking="Český pohár",
        )
        cup2 = Event.objects.create(
            name="ČP 2",
            date=date(current_year, 5, 1),
            organizer=self.club,
            type_for_ranking="Český pohár",
        )

        Result.objects.create(
            event=cup1, date=cup1.date, rider=self.rider,
            first_name=self.rider.first_name, last_name=self.rider.last_name,
            category="Boys 6", place=1, points=100,
            is_beginner=False, marked_20=True, marked_24=False,
        )
        Result.objects.create(
            event=cup2, date=cup2.date, rider=self.rider,
            first_name=self.rider.first_name, last_name=self.rider.last_name,
            category="Boys 6", place=2, points=90,
            is_beginner=False, marked_20=True, marked_24=False,
        )

        self.assertFalse(self.rider.is_qualify_to_cn_20)
        RiderQualifyToCNThread().run()
        self.rider.refresh_from_db()
        self.assertTrue(self.rider.is_qualify_to_cn_20)
        self.assertFalse(self.rider.is_qualify_to_cn_24)

    def test_qualify_to_cn_counts_starts_even_without_ranking_points(self):
        """Jezdec mimo bodované pozice (přeplněná kategorie) se kvalifikuje podle počtu startů."""
        current_year = date.today().year
        SeasonSettings.objects.create(year=current_year, qualify_to_cn=4)

        for i in range(4):
            cup = Event.objects.create(
                name=f"ČP {i + 1}",
                date=date(current_year, 4, 1 + i),
                organizer=self.club,
                type_for_ranking="Český pohár",
            )
            Result.objects.create(
                event=cup, date=cup.date, rider=self.rider,
                first_name=self.rider.first_name, last_name=self.rider.last_name,
                category="Boys 13-14", place=40, points=0,
                is_20=True, is_beginner=False, marked_20=False, marked_24=False,
            )

        self.assertFalse(self.rider.is_qualify_to_cn_20)
        RiderQualifyToCNThread().run()
        self.rider.refresh_from_db()
        self.assertTrue(self.rider.is_qualify_to_cn_20)
        self.assertFalse(self.rider.is_qualify_to_cn_24)


class Custom404Tests(TestCase):
    @override_settings(DEBUG=False)
    def test_unknown_route_returns_custom_404_page(self):
        response = self.client.get("/this-page-does-not-exist/")

        self.assertEqual(response.status_code, 404)
        self.assertContains(response, "Stránka nebyla nalezena", status_code=404)


class UnpaidMotoReportTests(TestCase):
    def setUp(self):
        self.club = Club.objects.create(team_name="Report Club")
        self.event = Event.objects.create(
            name="Moto report event",
            date=date.today(),
            organizer=self.club,
            type_for_ranking="Volný závod",
        )

    def test_flagged_count_excludes_rows_without_uci(self):
        paid_rider = Rider.objects.create(
            uci_id=10000000001,
            first_name="Paid",
            last_name="Rider",
            gender="Muž",
            date_of_birth=date(2010, 1, 1),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
        )
        unpaid_rider = Rider.objects.create(
            uci_id=10000000002,
            first_name="Unpaid",
            last_name="Rider",
            gender="Muž",
            date_of_birth=date(2010, 1, 2),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
        )

        Entry.objects.create(event=self.event, rider=paid_rider, payment_complete=True)
        Result.objects.create(
            event=self.event,
            rider=paid_rider,
            first_name=paid_rider.first_name,
            last_name=paid_rider.last_name,
            category="Boys 10",
            place=1,
        )
        Result.objects.create(
            event=self.event,
            rider=unpaid_rider,
            first_name=unpaid_rider.first_name,
            last_name=unpaid_rider.last_name,
            category="Boys 10",
            place=2,
        )

        RaceRun.objects.create(
            event=self.event,
            rider=paid_rider,
            category="Boys 10",
            round_type="MOTO",
            round_number=1,
            plate="101",
        )
        RaceRun.objects.create(
            event=self.event,
            rider=unpaid_rider,
            category="Boys 10",
            round_type="MOTO",
            round_number=1,
            plate="102",
        )

        missing_uci_result = Result.objects.create(
            event=self.event,
            first_name="Manual",
            last_name="Check",
            category="Boys 10",
        )
        RaceRun.objects.create(
            event=self.event,
            result=missing_uci_result,
            category="Boys 10",
            round_type="MOTO",
            round_number=1,
            plate="103",
        )

        report = build_unpaid_moto_report(self.event)

        self.assertEqual(report["flagged_count"], 1)
        self.assertEqual(len(report["confirmed_unpaid"]), 1)
        self.assertEqual(report["confirmed_unpaid"][0].uci_id, str(unpaid_rider.uci_id))
        self.assertEqual(len(report["missing_uci"]), 1)

    def test_report_ignores_moto_riders_without_matching_event_result(self):
        matched_rider = Rider.objects.create(
            uci_id=10000000003,
            first_name="Matched",
            last_name="Rider",
            gender="Muž",
            date_of_birth=date(2010, 1, 3),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
        )
        stray_rider = Rider.objects.create(
            uci_id=10000000004,
            first_name="Stray",
            last_name="Rider",
            gender="Muž",
            date_of_birth=date(2010, 1, 4),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
        )

        Result.objects.create(
            event=self.event,
            rider=matched_rider,
            first_name=matched_rider.first_name,
            last_name=matched_rider.last_name,
            category="Boys 10",
            place=5,
        )

        RaceRun.objects.create(
            event=self.event,
            rider=matched_rider,
            category="Boys 10",
            round_type="MOTO",
            round_number=1,
            plate="201",
            place="3rd",
        )
        RaceRun.objects.create(
            event=self.event,
            rider=stray_rider,
            category="Boys 10",
            round_type="MOTO",
            round_number=1,
            plate="202",
            place="4th",
        )

        report = build_unpaid_moto_report(self.event)

        self.assertEqual(report["flagged_count"], 1)
        self.assertEqual(len(report["confirmed_unpaid"]), 1)
        self.assertEqual(report["confirmed_unpaid"][0].uci_id, str(matched_rider.uci_id))

    def test_report_uses_motos_start_file_and_event_paid_entries_only(self):
        paid_rider = Rider.objects.create(
            uci_id=10000000005,
            first_name="Paid",
            last_name="Starter",
            gender="Muž",
            date_of_birth=date(2010, 1, 5),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            class_20="Boys 10",
            plate_text="101",
        )
        stray_rider = Rider.objects.create(
            uci_id=10000000006,
            first_name="Stray",
            last_name="Starter",
            gender="Muž",
            date_of_birth=date(2010, 1, 6),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            class_20="Boys 10",
            plate_text="102",
        )
        Entry.objects.create(
            event=self.event,
            rider=paid_rider,
            payment_complete=True,
            is_20=True,
            class_20="Boys 10",
        )

        with tempfile.TemporaryDirectory() as temp_media:
            with override_settings(MEDIA_ROOT=temp_media):
                target_dir = os.path.join(temp_media, "event_stats", str(self.event.pk))
                os.makedirs(target_dir, exist_ok=True)
                with open(os.path.join(target_dir, "motos__sample.html"), "w", encoding="utf-8") as handle:
                    handle.write(
                        """<html><body>
                        <table class="gridtable">
                        <caption>Boys 10 (2 Riders)</caption>
                        <tr><th>Plate</th><th>Club</th><th>Name</th><th>Moto 1</th></tr>
                        <tr><td>101</td><td>Report Club</td><td>Paid Starter</td><td>12 / 1</td></tr>
                        <tr><td>102</td><td>Report Club</td><td>Stray Starter</td><td>13 / 2</td></tr>
                        </table>
                        </body></html>"""
                    )

                report = build_unpaid_moto_report(self.event)

        self.assertEqual(report["flagged_count"], 1)
        self.assertEqual(len(report["confirmed_unpaid"]), 1)
        self.assertEqual(report["confirmed_unpaid"][0].last_name, "Starter")
        self.assertEqual(report["confirmed_unpaid"][0].plate, "102")
        self.assertEqual(report["confirmed_unpaid"][0].uci_id, str(stray_rider.uci_id))


class PaymentServiceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            first_name="Payment",
            last_name="Tester",
            username="payment_tester",
            email="payment_tester@example.com",
            password="StrongPass123!",
        )
        self.user.is_active = True
        self.user.save()

        self.other_user = User.objects.create_user(
            first_name="Other",
            last_name="User",
            username="other_user",
            email="other_user@example.com",
            password="StrongPass123!",
        )
        self.other_user.is_active = True
        self.other_user.save()

        self.club = Club.objects.create(team_name="Payment Club")
        self.entry_classes = EntryClasses.objects.create(
            event_name="Payment classes",
            beginners_1="Beginners 1",
            boys_6="Boys 6",
            cr_boys_12_and_under="Boys 12 and under",
            boys_16_fee=500,
            boys_16="Boys 16",
        )
        self.event = Event.objects.create(
            name="Payment race",
            date=date.today() + timedelta(days=30),
            organizer=self.club,
            classes_and_fees_like=self.entry_classes,
            reg_open=True,
            reg_open_from=timezone.now() - timedelta(days=1),
            reg_open_to=timezone.now() + timedelta(days=1),
            type_for_ranking="Volný závod",
        )
        self.second_event = Event.objects.create(
            name="Second payment race",
            date=date.today() + timedelta(days=40),
            organizer=self.club,
            classes_and_fees_like=self.entry_classes,
            reg_open=True,
            reg_open_from=timezone.now() - timedelta(days=1),
            reg_open_to=timezone.now() + timedelta(days=2),
            type_for_ranking="Volný závod",
        )
        self.rider = Rider.objects.create(
            uci_id=12345678999,
            first_name="Payment",
            last_name="Rider",
            gender="Muž",
            date_of_birth=date(2018, 1, 1),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            class_20="Boys 6",
            class_24="Boys 12 and under",
            class_beginner="Beginners 1",
        )

    def test_get_recent_pending_entries_uses_24_hour_window(self):
        fresh_entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
        )
        stale_entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            is_24=True,
            class_24="Boys 12 and under",
            fee_24=350,
        )
        old_timestamp = timezone.now() - timedelta(days=2)
        Entry.objects.filter(pk=stale_entry.pk).update(transaction_date=old_timestamp)

        recent_ids = list(get_recent_pending_entries().values_list("id", flat=True))

        self.assertIn(fresh_entry.id, recent_ids)
        self.assertNotIn(stale_entry.id, recent_ids)

    def test_remove_conflicting_cart_entries_deletes_duplicate_only_once(self):
        first_entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
        )
        duplicate_entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
        )

        duplicates = remove_conflicting_cart_entries(
            Entry.objects.filter(pk__in=[first_entry.pk, duplicate_entry.pk]).order_by("id")
        )

        self.assertEqual([entry.pk for entry in duplicates], [duplicate_entry.pk])
        self.assertTrue(Entry.objects.filter(pk=first_entry.pk).exists())
        self.assertFalse(Entry.objects.filter(pk=duplicate_entry.pk).exists())

    def test_remove_conflicting_cart_entries_removes_entry_when_other_user_has_same_slot(self):
        foreign_cart_entry = Entry.objects.create(
            user=self.other_user,
            event=self.event,
            rider=self.rider,
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
        )
        user_entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
        )

        duplicates = remove_conflicting_cart_entries(Entry.objects.filter(pk=user_entry.pk))

        self.assertEqual([entry.pk for entry in duplicates], [user_entry.pk])
        self.assertTrue(Entry.objects.filter(pk=foreign_cart_entry.pk).exists())
        self.assertFalse(Entry.objects.filter(pk=user_entry.pk).exists())


    def test_enrich_cart_entries_sets_display_class_and_total(self):
        beginner_entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            is_beginner=True,
            class_beginner="Beginners 1",
            fee_beginner=200,
        )
        cruiser_entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            is_24=True,
            class_24="Boys 12 and under",
            fee_24=350,
        )
        orders = list(Entry.objects.filter(pk__in=[beginner_entry.pk, cruiser_entry.pk]).order_by("id"))

        total_price = enrich_cart_entries(orders)

        self.assertEqual(total_price, 550)
        self.assertEqual(orders[0].event_class, "Beginners 1")
        self.assertEqual(orders[1].event_class, "Boys 12 and under")

    @patch("event.views.payment_helpers.stripe.checkout.Session.retrieve")
    def test_success_view_confirms_exact_session_even_when_entry_is_older_than_24_hours(self, retrieve_mock):
        self.client.force_login(self.user)
        entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            transaction_id="sess_exact_entry",
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
        )
        Entry.objects.filter(pk=entry.pk).update(
            transaction_date=timezone.now() - timedelta(days=3)
        )
        retrieve_mock.return_value = {
            "payment_status": "paid",
            "customer_details": {
                "name": "Exact Buyer",
                "email": "exact@example.com",
            },
        }

        response = self.client.get(
            reverse("event:success", kwargs={"pk": self.event.pk})
            + "?session_id=sess_exact_entry"
        )

        self.assertEqual(response.status_code, 200)
        entry.refresh_from_db()
        self.assertTrue(entry.payment_complete)
        self.assertEqual(entry.customer_email, "exact@example.com")

    @patch("event.views.payment_helpers.stripe.checkout.Session.retrieve")
    def test_success_credit_view_confirms_exact_session(self, retrieve_mock):
        self.client.force_login(self.user)
        credit_transaction = CreditTransaction.objects.create(
            user=self.user,
            amount=700,
            transaction_id="sess_credit_exact",
        )
        retrieve_mock.return_value = {
            "payment_status": "paid",
            "payment_intent": "pi_credit_exact",
        }

        response = self.client.get(
            reverse("event:success-credit") + "?session_id=sess_credit_exact"
        )

        self.assertRedirects(response, reverse("event:success-credit-update"))
        credit_transaction.refresh_from_db()
        self.user.refresh_from_db()
        self.assertTrue(credit_transaction.payment_complete)
        self.assertEqual(credit_transaction.payment_intent, "pi_credit_exact")
        self.assertEqual(self.user.credit, 700)

    def test_credit_view_shows_credit_transaction_types(self):
        self.client.force_login(self.user)
        entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            payment_complete=True,
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
        )
        CreditTransaction.objects.create(
            user=self.user,
            amount=700,
            payment_complete=True,
            payment_intent="pi_credit_history",
            kind=CreditTransaction.Kind.TOPUP,
        )
        CreditTransaction.objects.create(
            user=self.user,
            source_entry=entry,
            amount=300,
            payment_complete=True,
            payment_intent=f"Vrácení startovného za závod {self.event.name}",
            kind=CreditTransaction.Kind.CHECKOUT_REFUND,
        )

        response = self.client.get(reverse("event:credit"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Dobití kreditu")
        self.assertContains(response, "Vrácení startovného po checkoutu")
        self.assertContains(response, f"Vrácení startovného za závod {self.event.name}")

    def test_entry_checkout_creates_refund_credit_transaction(self):
        entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            payment_complete=True,
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
        )

        entry.checkout = True
        entry.save(update_fields=["checkout"])

        refund = CreditTransaction.objects.get(
            kind=CreditTransaction.Kind.CHECKOUT_REFUND,
            source_entry=entry,
        )
        self.user.refresh_from_db()
        self.assertEqual(refund.amount, 300)
        self.assertTrue(refund.payment_complete)
        self.assertEqual(refund.kind, CreditTransaction.Kind.CHECKOUT_REFUND)
        self.assertEqual(refund.source_entry_id, entry.pk)
        self.assertEqual(
            refund.payment_intent,
            f"Vrácení startovného za závod {self.event.name}",
        )
        self.assertEqual(self.user.credit, 300)

    def test_entry_checkout_uncheck_deletes_refund_credit_transaction(self):
        entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            payment_complete=True,
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
            checkout=True,
        )

        entry.checkout = False
        entry.save(update_fields=["checkout"])

        self.user.refresh_from_db()
        self.assertFalse(
            CreditTransaction.objects.filter(
                kind=CreditTransaction.Kind.CHECKOUT_REFUND,
                source_entry=entry,
            ).exists()
        )
        self.assertEqual(self.user.credit, 0)

    def test_entry_checkout_raises_validation_error_for_unpaid_entry(self):
        with self.assertRaises(ValidationError):
            Entry.objects.create(
                user=self.user,
                event=self.event,
                rider=self.rider,
                payment_complete=False,
                is_20=True,
                class_20="Boys 6",
                fee_20=300,
                checkout=True,
            )

    def test_entry_checkout_updates_refund_when_fee_changes(self):
        entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            payment_complete=True,
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
            checkout=True,
        )

        entry.fee_20 = 450
        entry.save(update_fields=["fee_20"])

        refund = CreditTransaction.objects.get(
            kind=CreditTransaction.Kind.CHECKOUT_REFUND,
            source_entry=entry,
        )
        self.user.refresh_from_db()
        self.assertEqual(refund.amount, 450)
        self.assertEqual(self.user.credit, 450)

    def test_entry_checkout_reassigns_refund_when_user_changes(self):
        entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            payment_complete=True,
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
            checkout=True,
        )

        entry.user = self.other_user
        entry.save(update_fields=["user"])

        refund = CreditTransaction.objects.get(
            kind=CreditTransaction.Kind.CHECKOUT_REFUND,
            source_entry=entry,
        )
        self.user.refresh_from_db()
        self.other_user.refresh_from_db()
        self.assertEqual(refund.user_id, self.other_user.id)
        self.assertEqual(self.user.credit, 0)
        self.assertEqual(self.other_user.credit, 300)

    def test_entry_checkout_updates_refund_when_event_changes(self):
        entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            payment_complete=True,
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
            checkout=True,
        )

        entry.event = self.second_event
        entry.save(update_fields=["event"])

        refund = CreditTransaction.objects.get(
            kind=CreditTransaction.Kind.CHECKOUT_REFUND,
            source_entry=entry,
        )
        self.assertEqual(
            refund.payment_intent,
            f"Vrácení startovného za závod {self.second_event.name}",
        )

    def test_apply_entry_checkout_creates_persistent_audit_log(self):
        entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            payment_complete=True,
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
        )

        changed = apply_entry_checkout(
            entry,
            checkout=True,
            actor=self.other_user,
            source="test_case",
            note="test audit note",
        )

        audit = EntryAuditLog.objects.get(entry=entry)
        self.assertTrue(changed)
        self.assertEqual(audit.action, EntryAuditLog.Action.CHECKOUT_CHANGED)
        self.assertEqual(audit.actor_id, self.other_user.id)
        self.assertEqual(audit.source, "test_case")
        self.assertEqual(audit.note, "test audit note")
        self.assertFalse(audit.old_checkout)
        self.assertTrue(audit.new_checkout)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_entry_checkout_sends_notification_emails(self):
        self.other_user.is_admin = True
        self.other_user.save(update_fields=["is_admin"])
        entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            payment_complete=True,
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
        )

        entry.checkout = True
        entry.save(update_fields=["checkout"])

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("Checkout refund vytvořen", mail.outbox[0].subject)
        self.assertIn(self.user.email, mail.outbox[0].to)
        self.assertIn(self.other_user.email, mail.outbox[0].to)

    def test_entry_checkout_logs_refund_amount_change(self):
        entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            payment_complete=True,
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
            checkout=True,
        )

        entry.fee_20 = 450
        entry.save(update_fields=["fee_20"])

        self.assertTrue(
            EntryAuditLog.objects.filter(
                entry=entry,
                action=EntryAuditLog.Action.REFUND_CONTEXT_CHANGED,
                note="Změna částky refundu: 300 -> 450 Kč",
            ).exists()
        )

    def test_entry_checkout_logs_refund_user_change(self):
        entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            payment_complete=True,
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
            checkout=True,
        )

        entry.user = self.other_user
        entry.save(update_fields=["user"])

        self.assertTrue(
            EntryAuditLog.objects.filter(
                entry=entry,
                action=EntryAuditLog.Action.REFUND_CONTEXT_CHANGED,
                note=f"Změna uživatele refundu: {self.user.id} -> {self.other_user.id}",
            ).exists()
        )

    def test_entry_checkout_logs_refund_event_change(self):
        entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            payment_complete=True,
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
            checkout=True,
        )

        entry.event = self.second_event
        entry.save(update_fields=["event"])

        self.assertTrue(
            EntryAuditLog.objects.filter(
                entry=entry,
                action=EntryAuditLog.Action.REFUND_CONTEXT_CHANGED,
                note=f"Změna závodu refundu: {self.event.id} -> {self.second_event.id}",
            ).exists()
        )

    def test_cancel_view_redirects_entry_checkout_back_to_confirm(self):
        self.client.force_login(self.user)
        session = self.client.session
        session["event"] = '{"event": %d}' % self.event.id
        session["riders_beginner"] = "[]"
        session["riders_20"] = "[]"
        session["riders_24"] = "[]"
        session.save()

        response = self.client.get(reverse("event:cancel") + "?source=entries")

        self.assertRedirects(response, reverse("event:confirm"), fetch_redirect_response=False)

    def test_checkout_allows_unregistration_after_registration_deadline_until_cancel_deadline(self):
        self.client.force_login(self.user)
        self.event.reg_open_to = timezone.now() - timedelta(hours=1)
        self.event.reg_cancel_to = timezone.now() + timedelta(days=2)
        self.event.save(update_fields=["reg_open_to", "reg_cancel_to"])
        Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            payment_complete=True,
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
        )

        response = self.client.get(reverse("event:checkout"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Odhlásit")

    def test_checkout_shows_closed_unregistration_state_after_cancel_deadline(self):
        self.client.force_login(self.user)
        self.event.reg_cancel_to = timezone.now() - timedelta(hours=1)
        self.event.save(update_fields=["reg_cancel_to"])
        Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            payment_complete=True,
            is_20=True,
            class_20="Boys 6",
            fee_20=300,
        )

        response = self.client.get(reverse("event:checkout"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Odhlášení uzavřeno")
        self.assertContains(response, self.rider.last_name)

    def test_entry_page_closes_after_registration_deadline_even_if_cancel_deadline_is_later(self):
        self.client.force_login(self.user)
        self.event.reg_open_to = timezone.now() - timedelta(hours=1)
        self.event.reg_cancel_to = timezone.now() + timedelta(days=2)
        self.event.save(update_fields=["reg_open_to", "reg_cancel_to"])

        response = self.client.get(reverse("event:entry", kwargs={"pk": self.event.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "event/reg-close.html")

    def test_confirm_view_renders_checkout_summary_from_session(self):
        self.client.force_login(self.user)
        session = self.client.session
        session["event"] = '{"event": %d}' % self.event.id
        session["riders_beginner"] = "[]"
        session["riders_20"] = '[{"model":"rider.rider","pk":1,"fields":{"uci_id":12345678999}}]'
        session["riders_24"] = "[]"
        session.save()

        response = self.client.get(reverse("event:confirm"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.event.name)
        self.assertContains(response, "Pokračovat k platbě")

    def test_entry_list_template_uses_data_hooks_instead_of_inline_handlers(self):
        template = (
            Path(settings.BASE_DIR) / "event" / "templates" / "event" / "entry-list.html"
        ).read_text(encoding="utf-8")

        self.assertIn("js/entries.js", template)
        self.assertNotIn("onclick=", template)
        self.assertNotIn("onkeyup=", template)
        self.assertIn("data-detail-url", template)

    @patch("event.views.views_entry.create_entry_checkout_session")
    def test_confirm_view_uses_checkout_session_service(self, create_checkout_session_mock):
        self.client.force_login(self.user)
        create_checkout_session_mock.return_value = SimpleNamespace(id="cs_test_entry")
        session = self.client.session
        session["event"] = '{"event": %d}' % self.event.id
        session["riders_beginner"] = "[]"
        session["riders_20"] = '[{"model":"rider.rider","pk":1,"fields":{"uci_id":12345678999}}]'
        session["riders_24"] = "[]"
        session.save()

        response = self.client.post(reverse("event:confirm"))

        self.assertEqual(response.status_code, 200)
        self.assertJSONEqual(response.content, {"id": "cs_test_entry"})
        create_checkout_session_mock.assert_called_once()

    @patch("event.views.views_entry.create_foreign_entry_checkout_session")
    def test_foreign_pay_view_uses_checkout_session_service(self, create_checkout_session_mock):
        create_checkout_session_mock.return_value = SimpleNamespace(
            id="cs_test_foreign",
            url="https://payments.example.test/checkout",
        )
        session = self.client.session
        session[foreign_summary_session_key(self.event.pk)] = json.dumps(
            {
                "customer_email": "foreign@example.com",
                "rows": [
                    {
                        "uci_id": "12345678901",
                        "first_name": "Foreign",
                        "last_name": "Rider",
                        "date_of_birth": "2010-01-01",
                        "sex": "Muž",
                        "plate": "11",
                        "nationality": "CZE",
                        "transponder_20": "123",
                        "transponder_24": "",
                        "challenge": True,
                        "championship": False,
                        "cruiser": False,
                    }
                ],
            }
        )
        session.save()

        response = self.client.post(
            reverse("event:entry-foreign-pay", kwargs={"pk": self.event.pk})
        )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response["Location"], "https://payments.example.test/checkout")
        create_checkout_session_mock.assert_called_once()

    def test_event_admin_templates_use_data_confirm_message(self):
        fees_template = (
            Path(settings.BASE_DIR) / "event" / "templates" / "event" / "fees-on-event.html"
        ).read_text(encoding="utf-8")
        receipts_template = (
            Path(settings.BASE_DIR) / "event" / "templates" / "event" / "cash-receipts-on-event.html"
        ).read_text(encoding="utf-8")

        self.assertIn("data-confirm-message", fees_template)
        self.assertNotIn("onclick=", fees_template)
        self.assertIn("data-confirm-message", receipts_template)
        self.assertNotIn("onclick=", receipts_template)

    def test_import_stats_template_uses_external_script_and_no_inline_handlers(self):
        template = (
            Path(settings.BASE_DIR) / "event" / "templates" / "event" / "import-stats.html"
        ).read_text(encoding="utf-8")

        self.assertIn("js/import_stats.js", template)
        self.assertIn('name="{{ overall_results_field.name }}"', template)
        self.assertIn("upload_sections", template)
        self.assertIn("Nenahráno", template)
        self.assertIn("Nahráno:", template)
        self.assertIn('name="delete_key"', template)
        self.assertIn("Zobrazit", template)
        self.assertIn("Smazat", template)
        self.assertIn("data-confirm-message", template)
        self.assertIn("bmx-page-surface", template)
        self.assertIn("bmx-card", template)
        self.assertIn("bmx-file-input", template)
        self.assertIn("import-stats-fade-up", template)
        self.assertNotIn("onclick=", template)
        self.assertNotIn("<script>", template)
        self.assertNotIn("<style>", template)
        self.assertNotIn("style=", template)

    def test_import_stats_dark_mode_styles_are_in_shared_stylesheet(self):
        stylesheet = (
            Path(settings.BASE_DIR) / "theme" / "static_src" / "src" / "styles.css"
        ).read_text(encoding="utf-8")

        self.assertIn(".bmx-page-surface", stylesheet)
        self.assertIn(".dark .bmx-card", stylesheet)
        self.assertIn(".dark .bmx-file-input", stylesheet)
        self.assertIn("@keyframes importStatsFadeUp", stylesheet)

    def test_event_admin_ec_template_uses_external_script_and_no_inline_script(self):
        template = (
            Path(settings.BASE_DIR) / "event" / "templates" / "event" / "event-admin-ec.html"
        ).read_text(encoding="utf-8")

        self.assertIn("js/event_admin_ec.js", template)
        self.assertNotIn("<script>", template)
        self.assertIn('id="ec-results-add-input"', template)
        self.assertIn('id="ec-results-inputs"', template)

    def test_event_admin_template_uses_external_script_and_confirm_hooks(self):
        template = (
            Path(settings.BASE_DIR) / "event" / "templates" / "event" / "event-admin.html"
        ).read_text(encoding="utf-8")

        self.assertIn("js/event_admin.js", template)
        self.assertIn("js/event_admin.js' %}?v=5", template)
        self.assertNotIn("<script>", template)
        self.assertIn("data-event-admin-form", template)
        self.assertIn("data-file-input", template)
        self.assertIn("data-file-selection", template)
        self.assertIn("data-confirm-message", template)
        self.assertIn("data-reset-after-download", template)
        self.assertIn("data-results-locked", template)
        self.assertNotIn("event.rem_entries_created", template)
        self.assertNotIn("event.rem_riders_created", template)
        self.assertNotIn("event.bem_entries_created", template)
        self.assertNotIn("event.bem_riders_created", template)

    def test_event_admin_script_preserves_submitter_action_before_disabling_button(self):
        script = (Path(settings.BASE_DIR) / "static" / "js" / "event_admin.js").read_text(
            encoding="utf-8"
        )

        hidden_input_index = script.index('actionInput.type = "hidden"')
        disabled_index = script.index("submitter.disabled = true")

        self.assertLess(hidden_input_index, disabled_index)
        self.assertIn('input[data-event-admin-action]', script)
        self.assertIn("input.remove()", script)
        self.assertIn("actionInput.name = submitter.name", script)
        self.assertIn('actionInput.value = submitter.value || "1"', script)
        self.assertIn('actionInput.dataset.eventAdminAction = "true"', script)
        self.assertIn("form.appendChild(actionInput)", script)
        self.assertIn('submitter.dataset.resetAfterDownload === "true"', script)
        self.assertIn("window.setTimeout", script)

    def test_foreign_entry_page_uses_external_script_and_no_inline_handlers(self):
        response = self.client.get(
            reverse("event:entry-foreign", kwargs={"pk": self.event.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "js/entry_foreign.js")
        self.assertNotContains(response, "onsubmit=")
        self.assertNotContains(response, "onclick=")
        self.assertNotContains(response, "onchange=")
        self.assertNotContains(response, "onblur=")
        self.assertNotContains(response, "oninput=")
        self.assertContains(response, "data-add-rider")
        self.assertContains(response, "data-fetch-rider")

    def test_cancel_view_redirects_credit_checkout_back_to_credit(self):
        self.client.force_login(self.user)

        response = self.client.get(reverse("event:cancel") + "?source=credit")

        self.assertRedirects(response, reverse("event:credit"), fetch_redirect_response=False)

    def test_cancel_view_redirects_foreign_checkout_back_to_summary(self):
        session = self.client.session
        session[foreign_summary_session_key(self.event.pk)] = '{"customer_email":"foreign@example.com","rows":[{"uci_id":"12345678901","first_name":"Foreign","last_name":"Rider","date_of_birth":"2010-01-01","sex":"Muž","plate":"11","nationality":"CZE","transponder_20":"123","transponder_24":"","challenge":true,"championship":false,"cruiser":false}]}'
        session.save()

        response = self.client.get(
            reverse("event:cancel") + f"?source=foreign&event_id={self.event.id}"
        )

        self.assertRedirects(
            response,
            reverse("event:entry-foreign-summary", kwargs={"pk": self.event.id}),
            fetch_redirect_response=False,
        )

    def test_cancel_view_foreign_follow_redirect_keeps_summary_payload(self):
        session = self.client.session
        session[foreign_summary_session_key(self.event.pk)] = '{"customer_email":"foreign@example.com","rows":[{"uci_id":"12345678901","first_name":"Foreign","last_name":"Rider","date_of_birth":"2010-01-01","sex":"Muž","plate":"11","nationality":"CZE","transponder_20":"123","transponder_24":"","challenge":true,"championship":false,"cruiser":false}]}'
        session.save()

        response = self.client.get(
            reverse("event:cancel") + f"?source=foreign&event_id={self.event.id}",
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "foreign@example.com")
        self.assertContains(response, "Foreign")

    def test_foreign_entry_form_ignores_summary_payload_of_other_event(self):
        session = self.client.session
        session[foreign_summary_session_key(self.second_event.pk)] = '{"customer_email":"foreign@example.com","rows":[{"uci_id":"12345678901","first_name":"Foreign","last_name":"Rider","date_of_birth":"2010-01-01","sex":"Muž","plate":"11","nationality":"CZE","transponder_20":"123","transponder_24":"","challenge":false,"championship":true,"cruiser":false}]}'
        session.save()

        response = self.client.get(
            reverse("event:entry-foreign", kwargs={"pk": self.event.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "foreign@example.com")
        self.assertNotContains(response, "12345678901")

    def test_foreign_entry_form_prefills_summary_payload_of_same_event(self):
        session = self.client.session
        session[foreign_summary_session_key(self.event.pk)] = '{"customer_email":"foreign@example.com","rows":[{"uci_id":"12345678901","first_name":"Foreign","last_name":"Rider","date_of_birth":"2010-01-01","sex":"Muž","plate":"11","nationality":"CZE","transponder_20":"123","transponder_24":"","challenge":true,"championship":false,"cruiser":false}]}'
        session.save()

        response = self.client.get(
            reverse("event:entry-foreign", kwargs={"pk": self.event.pk})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "12345678901")


class ForeignEntryHelperTests(TestCase):
    def setUp(self):
        self.club = Club.objects.create(team_name="Foreign Club")
        self.entry_classes = EntryClasses.objects.create(
            event_name="Foreign classes",
            boys_6="Boys 6",
            cr_boys_12_and_under="Cruiser 12 and under",
        )
        self.event = Event.objects.create(
            name="Foreign race",
            date=date.today() + timedelta(days=20),
            organizer=self.club,
            classes_and_fees_like=self.entry_classes,
            reg_open=True,
            reg_open_from=timezone.now() - timedelta(days=1),
            reg_open_to=timezone.now() + timedelta(days=1),
            type_for_ranking="Volný závod",
        )

    def test_validate_foreign_summary_payload_requires_date_of_birth(self):
        payload = {
            "customer_email": "foreign@example.com",
            "rows": [
                {
                    "first_name": "Anna",
                    "last_name": "Smith",
                    "uci_id": "12345678901",
                    "date_of_birth": "",
                    "plate": "12",
                    "category_20": True,
                    "category_24": False,
                }
            ],
        }

        self.assertFalse(validate_foreign_summary_payload(payload))

    def test_validate_foreign_summary_payload_rejects_championship_with_cruiser(self):
        payload = {
            "customer_email": "foreign@example.com",
            "rows": [
                {
                    "first_name": "Anna",
                    "last_name": "Smith",
                    "uci_id": "12345678901",
                    "date_of_birth": "2010-01-01",
                    "plate": "12",
                    "championship": True,
                    "cruiser": True,
                }
            ],
        }

        self.assertFalse(validate_foreign_summary_payload(payload))

    def test_enrich_foreign_summary_rows_supports_challenge_and_cruiser(self):
        summary_rows, total_fee = enrich_foreign_summary_rows(
            self.event,
            [
                {
                    "first_name": "Anna",
                    "last_name": "Smith",
                    "uci_id": "12345678901",
                    "date_of_birth": "2020-01-01",
                    "sex": "Muž",
                    "plate": "12",
                    "challenge": True,
                    "cruiser": True,
                }
            ],
        )

        self.assertEqual(len(summary_rows), 1)
        self.assertEqual(summary_rows[0]["selected_categories"], ["Challenge", "Cruiser"])
        self.assertEqual(summary_rows[0]["class_20"], "Boys 6")
        self.assertEqual(summary_rows[0]["class_24"], "Cruiser 12 and under")
        self.assertEqual(summary_rows[0]["fee_20"], 0)
        self.assertEqual(summary_rows[0]["fee_24"], 0)
        self.assertEqual(total_fee, 0)

    def test_build_public_entry_rows_marks_foreign_entries(self):
        foreign_entry = EntryForeign.objects.create(
            event=self.event,
            transaction_id="sess_123",
            first_name="Péter",
            last_name="Balogh",
            uci_id="10115844151",
            gender="Muž",
            nationality="HUN",
            plate="15",
            is_20=True,
            class_20="Elite 17+",
            fee_20=400,
            payment_complete=True,
        )

        rows = build_public_entry_rows([foreign_entry], is_foreign=True)

        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].is_foreign)
        self.assertEqual(rows[0].club, "HUN")
        self.assertEqual(rows[0].category, "Elite 17+")

    def test_build_public_entry_rows_returns_both_categories_for_single_entry(self):
        foreign_entry = EntryForeign.objects.create(
            event=self.event,
            transaction_id="sess_multi",
            first_name="David",
            last_name="Průša",
            uci_id="10047037910",
            gender="Muž",
            nationality="CZE",
            plate="0",
            is_20=True,
            is_24=True,
            class_20="Master 30+",
            class_24="Cruiser",
            fee_20=400,
            fee_24=400,
            payment_complete=True,
        )

        rows = build_public_entry_rows([foreign_entry], is_foreign=True)

        self.assertEqual(len(rows), 2)
        self.assertEqual({row.category for row in rows}, {"Master 30+", "Cruiser"})

    def test_entry_foreign_save_normalizes_uci_id(self):
        entry = EntryForeign.objects.create(
            event=self.event,
            transaction_id="sess_normalized_uci",
            first_name="Péter",
            last_name="Balogh",
            uci_id="100 459 968",
            gender="Muž",
            nationality="HUN",
            plate="15",
            is_20=True,
            class_20="Elite 17+",
            fee_20=400,
            payment_complete=True,
        )

        self.assertEqual(entry.uci_id, "100459968")

    def test_sync_paid_foreign_riders_creates_missing_foreign_rider(self):
        EntryForeign.objects.create(
            event=self.event,
            transaction_id="sess_sync",
            first_name="Péter",
            last_name="Balogh",
            uci_id="10115844151",
            date_of_birth=date(1980, 7, 8),
            gender="Muž",
            nationality="HUN",
            plate="15",
            transponder_20="TR-20",
            transponder_24="TR-24",
            is_24=True,
            class_24="Cruiser",
            fee_24=400,
            payment_complete=True,
        )

        sync_paid_foreign_riders(self.event, "sess_sync")

        foreign_rider = ForeignRider.objects.get(uci_id=10115844151)
        self.assertEqual(foreign_rider.first_name, "Péter")
        self.assertEqual(foreign_rider.state, "HUN")
        self.assertEqual(foreign_rider.class_24, "Cruiser")

    def test_sync_paid_foreign_riders_handles_formatted_uci_id(self):
        EntryForeign.objects.create(
            event=self.event,
            transaction_id="sess_sync_spaced",
            first_name="Péter",
            last_name="Balogh",
            uci_id="100 459 968",
            date_of_birth=date(1980, 7, 8),
            gender="Muž",
            nationality="HUN",
            plate="15",
            transponder_20="TR-20",
            is_20=True,
            class_20="Boys 6",
            fee_20=400,
            payment_complete=True,
        )

        sync_paid_foreign_riders(self.event, "sess_sync_spaced")

        foreign_rider = ForeignRider.objects.get(uci_id=100459968)
        self.assertEqual(foreign_rider.first_name, "Péter")

    @patch("event.views.payment_helpers._construct_stripe_event")
    def test_webhook_ignoruje_platbu_event_controlu_na_sdilenem_uctu(self, construct_event_mock):
        """Stripe účet sdílíme s bikody.com, takže sem chodí i jejich platby.

        Poznají se podle metadat, která Event Control u každé své session
        zakládá; tenhle web u svých žádná nemá. Bez rozlišení by se pro cizí
        platbu zbytečně třikrát sáhlo do databáze a v logu by po ní nezůstala
        stopa — ztracená vlastní platba by pak vypadala úplně stejně.
        """
        construct_event_mock.return_value = {
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_live_z_event_controlu",
                    "payment_status": "paid",
                    "metadata": {"wallet_topup_session_id": "0f0f0f0f-0000-0000-0000-000000000000"},
                }
            },
        }

        with patch("event.views.payment_helpers.CreditTransaction.objects") as credit_mock:
            response = self.client.post(
                reverse("event:stripe-credit-webhook"),
                data="{}",
                content_type="application/json",
                HTTP_STRIPE_SIGNATURE="sig_test",
            )

        self.assertEqual(response.status_code, 200)
        # Do našich tabulek se vůbec nesáhlo — není proč.
        credit_mock.select_for_update.assert_not_called()

    @patch("event.views.payment_helpers._construct_stripe_event")
    def test_webhook_marks_foreign_entries_paid_and_syncs_foreign_rider(self, construct_event_mock):
        foreign_entry = EntryForeign.objects.create(
            event=self.event,
            transaction_id="sess_foreign_webhook",
            first_name="Péter",
            last_name="Balogh",
            date_of_birth=date(1980, 7, 8),
            uci_id="10115844151",
            gender="Muž",
            nationality="HUN",
            club="",
            transponder="TR-20",
            is_20=True,
            class_20="Elite 17+",
            fee_20=400,
            payment_complete=False,
        )
        construct_event_mock.return_value = {
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "sess_foreign_webhook",
                    "payment_status": "paid",
                    "payment_intent": "pi_foreign",
                    "customer_details": {
                        "name": "Foreign Buyer",
                        "email": "foreign@example.com",
                    },
                }
            },
        }

        response = self.client.post(
            reverse("event:stripe-credit-webhook"),
            data="{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="sig_test",
        )

        self.assertEqual(response.status_code, 200)
        foreign_entry.refresh_from_db()
        self.assertTrue(foreign_entry.payment_complete)
        self.assertEqual(foreign_entry.customer_email, "foreign@example.com")
        foreign_rider = ForeignRider.objects.get(uci_id=10115844151)
        self.assertEqual(foreign_rider.first_name, "Péter")
        self.assertEqual(foreign_rider.state, "HUN")

    @patch("event.views.payment_helpers.stripe.checkout.Session.retrieve")
    def test_foreign_success_view_syncs_rider_even_when_entry_was_already_marked_paid(self, retrieve_mock):
        EntryForeign.objects.create(
            event=self.event,
            transaction_id="sess_foreign_success",
            first_name="Nina",
            last_name="Meyer",
            date_of_birth=date(2005, 5, 4),
            uci_id="10123456789",
            gender="Žena",
            nationality="GER",
            plate="G7",
            transponder_20="TX20",
            is_20=True,
            class_20="Boys 6",
            fee_20=400,
            payment_complete=True,
        )
        retrieve_mock.return_value = {
            "payment_status": "paid",
            "customer_details": {
                "name": "Foreign Buyer",
                "email": "foreign@example.com",
            },
        }

        response = self.client.get(
            reverse("event:entry-foreign-success", kwargs={"pk": self.event.pk})
            + "?session_id=sess_foreign_success"
        )

        self.assertEqual(response.status_code, 200)
        foreign_rider = ForeignRider.objects.get(uci_id=10123456789)
        self.assertEqual(foreign_rider.first_name, "Nina")
        self.assertEqual(foreign_rider.state, "GER")


class BalanceRecalculationViewTests(TestCase):
    def setUp(self):
        self.staff_user = User.objects.create_user(
            first_name="Staff",
            last_name="Tester",
            username="staff_tester",
            email="staff_tester@example.com",
            password="StrongPass123!",
        )
        self.staff_user.is_active = True
        self.staff_user.is_staff = True
        self.staff_user.save()

    @patch("event.views.views_payment.recalculate_all_balances")
    def test_recalculate_balances_view_renders_status_page(self, recalculate_mock):
        self.client.force_login(self.staff_user)

        response = self.client.get(reverse("event:recalculate_balances_view"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Kontrola kreditu")
        self.assertContains(response, "Stavy kreditů byly úspěšně překontrolovány.")
        recalculate_mock.assert_called_once()


class EventAdminViewTests(TestCase):
    def setUp(self):
        self.staff_user = User.objects.create_user(
            first_name="Admin",
            last_name="Tester",
            username="admin_tester",
            email="admin_tester@example.com",
            password="StrongPass123!",
        )
        self.staff_user.is_active = True
        self.staff_user.is_staff = True
        self.staff_user.save()

        self.club = Club.objects.create(team_name="Admin Club")
        self.event = Event.objects.create(
            name="Admin Race",
            date=date.today() + timedelta(days=7),
            organizer=self.club,
            reg_open=False,
            type_for_ranking="Volný závod",
        )
        self.rider = Rider.objects.create(
            uci_id=10000000010,
            first_name="Czech",
            last_name="Rider",
            gender="Muž",
            date_of_birth=date(2010, 1, 1),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            plate=33,
            class_20="Boys 15",
        )

    def test_event_admin_counts_czech_and_foreign_riders_in_kpi(self):
        Entry.objects.create(
            event=self.event,
            rider=self.rider,
            is_20=True,
            class_20="Boys 15",
            fee_20=400,
            payment_complete=True,
        )
        EntryForeign.objects.create(
            event=self.event,
            transaction_id="sess_foreign_admin",
            first_name="Foreign",
            last_name="Rider",
            uci_id="10115844151",
            gender="Muž",
            nationality="HUN",
            club="Foreign Club",
            transponder="TR-20",
            is_20=True,
            class_20="Boys 15",
            fee_20=400,
            payment_complete=True,
        )

        self.client.force_login(self.staff_user)

        response = self.client.get(reverse("event:event-admin", kwargs={"pk": self.event.id}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["sum_of_riders"], 2)
        self.assertEqual(response.context["sum_of_fees"], 800)
        self.assertEqual(response.context["asociation_fee"], 40)
        self.assertContains(response, ">2</p>", html=False)
        self.assertContains(response, "800 CZK")
        self.assertContains(response, "40 CZK")

    def test_event_admin_renders_when_legacy_event_has_missing_organizer_and_commission_fee(self):
        self.client.force_login(self.staff_user)
        self.event.organizer = None
        self.event.commission_fee = None

        with patch("event.views.views_admin.get_object_or_404", return_value=self.event):
            response = self.client.get(reverse("event:event-admin", kwargs={"pk": self.event.id}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["asociation_fee"], 0)
        self.assertContains(response, "Volný závod")

    def test_event_admin_links_mcr_club_teams_control_for_team_championship(self):
        self.client.force_login(self.staff_user)
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.save(update_fields=["type_for_ranking"])

        response = self.client.get(reverse("event:event-admin", kwargs={"pk": self.event.id}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "MČR družstev")
        self.assertContains(response, reverse("event:mcr-club-teams-admin", kwargs={"pk": self.event.id}))

    def test_mcr_club_teams_admin_shows_roster_ordered_by_name(self):
        self.client.force_login(self.staff_user)
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.save(update_fields=["type_for_ranking", "date"])
        alpha = McrClubTeam.objects.create(year=2026, club=self.club, name="Alpha", manager_name="Manager A")
        zeta = McrClubTeam.objects.create(year=2026, club=self.club, name="Zeta", manager_name="Manager Z")
        McrClubTeamMember.objects.create(team=alpha, rider=self.rider, wheel=McrClubTeamMember.WHEEL_20, position=1)

        response = self.client.get(reverse("event:mcr-club-teams-admin", kwargs={"pk": self.event.id}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Soupis přihlášených družstev")
        team_names = list(response.context["teams"].values_list("name", flat=True))
        self.assertEqual(team_names, ["Alpha", "Zeta"])
        self.assertEqual(response.context["teams_count"], 2)
        self.assertEqual(response.context["riders_count"], 1)
        self.assertContains(response, "Czech Rider")
        self.assertLess(response.content.decode().index("Alpha"), response.content.decode().index("Zeta"))

    def test_mcr_club_teams_roster_route_downloads_native_pdf(self):
        self.client.force_login(self.staff_user)
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.save(update_fields=["type_for_ranking", "date"])
        team = McrClubTeam.objects.create(year=2026, club=self.club, name="Alpha", manager_name="Manager A")
        McrClubTeamMember.objects.create(team=team, rider=self.rider, wheel=McrClubTeamMember.WHEEL_20, position=1)

        response = self.client.get(reverse("event:mcr-club-teams-roster", kwargs={"pk": self.event.id}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn('filename="mcr-klubu-soupis-druzstev-', response["Content-Disposition"])
        self.assertTrue(response.content.startswith(b"%PDF"))

    def test_mcr_club_teams_control_rejects_non_team_championship(self):
        self.client.force_login(self.staff_user)

        response = self.client.get(reverse("event:mcr-club-teams-admin", kwargs={"pk": self.event.id}))

        self.assertEqual(response.status_code, 404)

    def test_mcr_club_teams_admin_can_open_registration_for_event_year(self):
        self.client.force_login(self.staff_user)
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.save(update_fields=["type_for_ranking", "date"])
        SeasonSettings.objects.create(year=2026, mcr_club_registration_open=False)

        response = self.client.post(
            reverse("event:mcr-club-teams-admin", kwargs={"pk": self.event.id}),
            {"action": "open_registration"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"],
            reverse("event:mcr-club-teams-admin", kwargs={"pk": self.event.id}),
        )
        self.assertTrue(
            SeasonSettings.objects.get(year=2026).mcr_club_registration_open
        )

    def test_mcr_club_teams_admin_can_close_registration_for_event_year(self):
        self.client.force_login(self.staff_user)
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.save(update_fields=["type_for_ranking", "date"])
        SeasonSettings.objects.create(year=2026, mcr_club_registration_open=True)

        response = self.client.post(
            reverse("event:mcr-club-teams-admin", kwargs={"pk": self.event.id}),
            {"action": "close_registration"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            SeasonSettings.objects.get(year=2026).mcr_club_registration_open
        )

    def test_mcr_club_teams_admin_defaults_registration_to_open_without_season_settings(self):
        self.client.force_login(self.staff_user)
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.save(update_fields=["type_for_ranking", "date"])

        response = self.client.get(reverse("event:mcr-club-teams-admin", kwargs={"pk": self.event.id}))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["registration_open"])

    def test_mcr_club_teams_admin_shows_total_entry_fee_in_hero(self):
        self.client.force_login(self.staff_user)
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.save(update_fields=["type_for_ranking", "date"])
        McrClubTeam.objects.create(year=2026, club=self.club, name="Alpha", manager_name="Manager A")
        McrClubTeam.objects.create(year=2026, club=self.club, name="Zeta", manager_name="Manager Z")

        response = self.client.get(reverse("event:mcr-club-teams-admin", kwargs={"pk": self.event.id}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["entry_fee_total"], 4000)
        self.assertContains(response, "4 000 Kč")

    def test_mcr_club_teams_admin_shows_ops_upload_fields(self):
        self.client.force_login(self.staff_user)
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.save(update_fields=["type_for_ranking", "date"])
        McrClubTeam.objects.create(year=2026, club=self.club, name="Alpha", manager_name="Manager A")
        inactive_club = Club.objects.create(team_name="Inactive Club", is_active=False)
        McrClubTeam.objects.create(year=2026, club=inactive_club, name="Hidden", manager_name="Manager H")

        response = self.client.get(reverse("event:mcr-club-teams-admin", kwargs={"pk": self.event.id}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "MČR klubů Ops")
        self.assertContains(response, "Stáhnout přihlášené jezdce")
        self.assertContains(response, "Stáhnout bodovací tabulku")
        self.assertContains(response, "Tisk výsledků")
        self.assertContains(response, 'name="club_id"')
        self.assertContains(response, self.club.team_name)
        score_club_names = list(response.context["mcr_score_table_clubs"].values_list("team_name", flat=True))
        self.assertEqual(score_club_names, [self.club.team_name])
        self.assertNotIn(inactive_club.team_name, score_club_names)
        self.assertContains(response, 'name="overall_results"')
        self.assertNotContains(response, 'name="motos_results"')
        self.assertNotContains(response, 'name="1_4_results"')

    def test_mcr_club_teams_admin_uploads_ops_results_and_redirects_back(self):
        self.client.force_login(self.staff_user)
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.save(update_fields=["type_for_ranking", "date"])
        upload = SimpleUploadedFile(
            "qf.html",
            b"<html><body><table></table></body></html>",
            content_type="text/html",
        )

        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                response = self.client.post(
                    reverse("event:mcr-club-teams-admin", kwargs={"pk": self.event.id}),
                    {"overall_results": upload},
                )

                self.assertEqual(response.status_code, 302)
                self.assertEqual(
                    response["Location"],
                    reverse("event:mcr-club-teams-admin", kwargs={"pk": self.event.id}),
                )
                stats_dir = Path(media_root) / "event_stats" / str(self.event.id)
                self.assertTrue((stats_dir / "overall_results__qf.html").exists())

    def test_mcr_club_teams_admin_uploads_rem_tsv_into_race_runs(self):
        self.client.force_login(self.staff_user)
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.save(update_fields=["type_for_ranking", "date"])
        tsv = "\t".join([
            "EVENT_NAME", "FIRST_NAME", "LAST_NAME", "CLUB", "CLASS", "UCIID", "PLATE",
            "MOTO1_GATE", "MOTO1_LANE", "MOTO1_PLACE", "MOTO1_RACE_POINTS", "MOTO1_MOTO_POINTS", "MOTO1_TIME",
        ])
        tsv += "\n" + "\t".join([
            self.event.name, self.rider.first_name, self.rider.last_name, self.club.team_name, "Boys 15-16",
            str(self.rider.uci_id), self.rider.plate_display, "12", "3", "1st", "8", "1", "31.123",
        ])
        upload = SimpleUploadedFile("chip-results.txt", tsv.encode("utf-8"), content_type="text/plain")

        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                response = self.client.post(
                    reverse("event:mcr-club-teams-admin", kwargs={"pk": self.event.id}),
                    {"overall_results": upload},
                )

                self.assertEqual(response.status_code, 302)
                run = RaceRun.objects.get(event=self.event, rider=self.rider, round_type="MOTO", round_number=1)
                self.assertEqual(run.category, "Boys 15-16")
                self.assertEqual(run.gate, 12)
                self.assertEqual(run.lane, 3)
                self.assertEqual(run.place, "1st")
                self.assertEqual(run.race_points, 8)
                self.assertEqual(run.finish_time, 31.123)

    def test_mcr_club_teams_score_table_downloads_roster_pdf(self):
        self.client.force_login(self.staff_user)
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.classes_and_fees_like = EntryClasses.objects.create(event_name="MČR score classes")
        self.event.save(update_fields=["type_for_ranking", "date", "classes_and_fees_like"])
        team = McrClubTeam.objects.create(year=2026, club=self.club, name="Alpha", manager_name="Manager A")
        McrClubTeamMember.objects.create(team=team, rider=self.rider, wheel=McrClubTeamMember.WHEEL_20, position=1)
        second_team = McrClubTeam.objects.create(year=2026, club=self.club, name="Beta", manager_name="Manager B")
        McrClubTeamMember.objects.create(team=second_team, rider=self.rider, wheel=McrClubTeamMember.WHEEL_24, position=1)

        with patch("event.views.views_admin.resolve_event_classes", return_value="MČR kategorie") as resolve_mock:
            response = self.client.get(
                reverse("event:mcr-club-teams-score-table", kwargs={"pk": self.event.id}),
                {"club_id": self.club.id},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn('filename="mcr-klubu-bodovaci-tabulka-', response["Content-Disposition"])
        self.assertTrue(response.content.startswith(b"%PDF"))
        self.assertEqual(sorted(call.kwargs["is_20"] for call in resolve_mock.call_args_list), [False, True])
        with pikepdf.Pdf.open(BytesIO(response.content)) as pdf:
            self.assertEqual(len(pdf.pages), 2)

    def test_mcr_club_teams_score_table_requires_selected_active_club(self):
        self.client.force_login(self.staff_user)
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.save(update_fields=["type_for_ranking", "date"])

        response = self.client.get(reverse("event:mcr-club-teams-score-table", kwargs={"pk": self.event.id}))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"],
            reverse("event:mcr-club-teams-admin", kwargs={"pk": self.event.id}),
        )

    def test_mcr_club_teams_results_pdf_downloads_latest_phase_pdf(self):
        self.client.force_login(self.staff_user)
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.save(update_fields=["type_for_ranking", "date"])
        team = McrClubTeam.objects.create(year=2026, club=self.club, name="Alpha", manager_name="Manager A")
        McrClubTeamMember.objects.create(team=team, rider=self.rider, wheel=McrClubTeamMember.WHEEL_20, position=1)
        RaceRun.objects.create(
            event=self.event,
            rider=self.rider,
            round_type="MOTO",
            round_number=1,
            heat_code="Moto 1",
            plate=str(self.rider.plate_display),
            is_20=True,
            place="1st",
            race_points=8,
            qualified_to_next_round=True,
        )
        RaceRun.objects.create(
            event=self.event,
            rider=self.rider,
            round_type="MOTO",
            round_number=2,
            heat_code="Moto 2",
            plate=str(self.rider.plate_display),
            is_20=True,
            place="2nd",
            race_points=7,
            qualified_to_next_round=True,
        )
        RaceRun.objects.create(
            event=self.event,
            rider=self.rider,
            round_type="F2",
            heat_code="SF 1",
            plate=str(self.rider.plate_display),
            is_20=True,
            place="5th",
            race_points=8,
            qualified_to_next_round=False,
        )

        response = self.client.get(reverse("event:mcr-club-teams-results-pdf", kwargs={"pk": self.event.id}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn('filename="mcr-klubu-vysledky-', response["Content-Disposition"])
        self.assertTrue(response.content.startswith(b"%PDF"))
        with pikepdf.Pdf.open(BytesIO(response.content)) as pdf:
            media_box = pdf.pages[0].MediaBox
            self.assertLess(float(media_box[2]), float(media_box[3]))
        from event.views.views_admin import _get_mcr_club_results_rows
        rows = _get_mcr_club_results_rows(self.event, "F2")
        self.assertEqual(rows[0]["points_total"], 23)
        self.assertEqual(rows[0]["team"].manager_name, "Manager A")
        rider_row = rows[0]["rider_results"][0]
        self.assertEqual(rider_row["points"], 23)
        self.assertEqual(rider_row["plate"], self.rider.plate_display)
        self.assertIn("category", rider_row)
        self.assertEqual(rider_row["runs"]["moto_1"], "1st / 8")
        self.assertEqual(rider_row["runs"]["moto_2"], "2nd / 7")
        self.assertEqual(rider_row["runs"]["f2"], "5th / 8")
        self.assertEqual(rider_row["runs"]["final"], "")

    def test_mcr_club_results_sort_tiebreaks_by_best_rider_points(self):
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.save(update_fields=["type_for_ranking", "date"])
        riders = [
            self.rider,
            Rider.objects.create(
                uci_id=10000000011,
                first_name="Second",
                last_name="Rider",
                gender="Muž",
                date_of_birth=date(2010, 1, 1),
                club=self.club,
                is_active=True,
                is_approved=True,
                valid_licence=True,
                plate=34,
                class_20="Boys 15",
            ),
            Rider.objects.create(
                uci_id=10000000012,
                first_name="Third",
                last_name="Rider",
                gender="Muž",
                date_of_birth=date(2010, 1, 1),
                club=self.club,
                is_active=True,
                is_approved=True,
                valid_licence=True,
                plate=35,
                class_20="Boys 15",
            ),
            Rider.objects.create(
                uci_id=10000000013,
                first_name="Fourth",
                last_name="Rider",
                gender="Muž",
                date_of_birth=date(2010, 1, 1),
                club=self.club,
                is_active=True,
                is_approved=True,
                valid_licence=True,
                plate=36,
                class_20="Boys 15",
            ),
        ]
        alpha = McrClubTeam.objects.create(year=2026, club=self.club, name="Alpha", manager_name="Manager A")
        beta = McrClubTeam.objects.create(year=2026, club=self.club, name="Beta", manager_name="Manager B")
        for index, rider in enumerate(riders[:2], start=1):
            McrClubTeamMember.objects.create(team=alpha, rider=rider, wheel=McrClubTeamMember.WHEEL_20, position=index)
        for index, rider in enumerate(riders[2:], start=1):
            McrClubTeamMember.objects.create(team=beta, rider=rider, wheel=McrClubTeamMember.WHEEL_20, position=index)
        for rider, points in zip(riders, [6, 4, 5, 5]):
            RaceRun.objects.create(
                event=self.event,
                rider=rider,
                round_type="MOTO",
                round_number=1,
                plate=str(rider.plate_display),
                is_20=True,
                race_points=points,
            )

        from event.views.views_admin import _get_mcr_club_results_rows
        rows = _get_mcr_club_results_rows(self.event, "MOTO")

        self.assertEqual([row["team"].name for row in rows[:2]], ["Alpha", "Beta"])
        self.assertEqual(rows[0]["points_total"], rows[1]["points_total"])
        self.assertEqual(rows[0]["individual_points"], [6, 4])
        self.assertEqual(rows[1]["individual_points"], [5, 5])

    def test_mcr_club_results_include_four_member_team(self):
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.save(update_fields=["type_for_ranking", "date"])
        team = McrClubTeam.objects.create(year=2026, club=self.club, name="Four Riders", manager_name="Manager A")
        riders = [self.rider]
        for index in range(2, 5):
            riders.append(
                Rider.objects.create(
                    uci_id=10000000020 + index,
                    first_name=f"Rider {index}",
                    last_name="Test",
                    gender="Muž",
                    date_of_birth=date(2010, 1, 1),
                    club=self.club,
                    is_active=True,
                    is_approved=True,
                    valid_licence=True,
                    plate=40 + index,
                    class_20="Boys 15",
                )
            )
        for index, rider in enumerate(riders, start=1):
            McrClubTeamMember.objects.create(team=team, rider=rider, wheel=McrClubTeamMember.WHEEL_20, position=index)
            RaceRun.objects.create(
                event=self.event,
                rider=rider,
                round_type="MOTO",
                round_number=1,
                plate=str(rider.plate_display),
                is_20=True,
                race_points=index,
            )

        from event.views.views_admin import _get_mcr_club_results_rows
        rows = _get_mcr_club_results_rows(self.event, "MOTO")

        self.assertEqual(len(rows[0]["rider_results"]), 4)
        self.assertEqual(rows[0]["points_total"], 10)

    def test_points_follow_the_wheel_the_rider_actually_raced(self):
        """Špatně zapsané kolo v soupisce nesmí družstvo připravit o body."""
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.save(update_fields=["type_for_ranking", "date"])
        team = McrClubTeam.objects.create(year=2026, club=self.club, name="Cruiser Team", manager_name="Manager A")
        # V soupisce 20", jenže REM ho pustil do cruiseru.
        McrClubTeamMember.objects.create(
            team=team, rider=self.rider, wheel=McrClubTeamMember.WHEEL_20, position=1
        )
        RaceRun.objects.create(
            event=self.event,
            rider=self.rider,
            round_type="MOTO",
            round_number=1,
            category="Cruiser TOP",
            plate=str(self.rider.plate_display),
            is_20=False,
            race_points=7,
        )

        from event.views.views_admin import _get_mcr_club_results_rows
        rows = _get_mcr_club_results_rows(self.event, "MOTO")

        self.assertEqual(rows[0]["points_total"], 7)
        self.assertEqual(rows[0]["active_count"], 1)

    def test_rider_entered_on_both_wheels_does_not_score_the_same_runs_twice(self):
        """Jezdec zapsaný na 20" i 24" bere v každém družstvu jen své jízdy."""
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.save(update_fields=["type_for_ranking", "date"])
        team_20 = McrClubTeam.objects.create(year=2026, club=self.club, name="Team 20", manager_name="Manager A")
        team_24 = McrClubTeam.objects.create(year=2026, club=self.club, name="Team 24", manager_name="Manager B")
        McrClubTeamMember.objects.create(
            team=team_20, rider=self.rider, wheel=McrClubTeamMember.WHEEL_20, position=1
        )
        McrClubTeamMember.objects.create(
            team=team_24, rider=self.rider, wheel=McrClubTeamMember.WHEEL_24, position=1
        )
        RaceRun.objects.create(
            event=self.event, rider=self.rider, round_type="MOTO", round_number=1,
            category="Boys 15-16", plate=str(self.rider.plate_display), is_20=True, race_points=8,
        )
        RaceRun.objects.create(
            event=self.event, rider=self.rider, round_type="MOTO", round_number=1,
            category="Cruiser TOP", plate=str(self.rider.plate_display), is_20=False, race_points=3,
        )

        from event.views.views_admin import _get_mcr_club_results_rows
        points = {row["team"].name: row["points_total"] for row in _get_mcr_club_results_rows(self.event, "MOTO")}

        self.assertEqual(points["Team 20"], 8)
        self.assertEqual(points["Team 24"], 3)

    def test_member_without_any_runs_stays_at_zero(self):
        """Kdo v závodě nejel, nedostane body z cizího kola ani omylem."""
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.save(update_fields=["type_for_ranking", "date"])
        team = McrClubTeam.objects.create(year=2026, club=self.club, name="Empty", manager_name="Manager A")
        McrClubTeamMember.objects.create(
            team=team, rider=self.rider, wheel=McrClubTeamMember.WHEEL_20, position=1
        )

        from event.views.views_admin import _get_mcr_club_results_rows
        rows = _get_mcr_club_results_rows(self.event, "MOTO")

        self.assertEqual(rows[0]["points_total"], 0)
        self.assertEqual(rows[0]["active_count"], 0)

    def test_rem_exports_create_missing_media_directories(self):
        Entry.objects.create(
            event=self.event,
            rider=self.rider,
            is_20=True,
            class_20="Boys 15",
            fee_20=400,
            payment_complete=True,
        )

        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                rem_riders = REMRiders()
                rem_riders.event = self.event
                rem_riders.create_all_riders_list()

                all_riders_path = Path(media_root) / "rem_riders" / f"REM_ALL_RIDERS_FOR_RACE_ID-{self.event.id}.xlsx"
                self.assertTrue(all_riders_path.exists())

                rem_entries = REMRiders()
                rem_entries.event = self.event
                rem_entries.create_entries_list()

                entries_path = Path(media_root) / "rem_entries" / f"REM_ENTRIES_FOR_RACE_ID-{self.event.id}.xlsx"
                self.assertTrue(entries_path.exists())

    def test_mcr_club_teams_rem_entries_export_uses_team_name_column(self):
        self.client.force_login(self.staff_user)
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.classes_and_fees_like = EntryClasses.objects.create(
            event_name="MČR REM classes",
            boys_16="MČR Boys 16",
        )
        self.event.save(update_fields=["type_for_ranking", "date", "classes_and_fees_like"])
        self.rider.transponder_20 = "CHIP20"
        self.rider.save(update_fields=["transponder_20"])
        SeasonSettings.objects.create(year=2026, mcr_club_registration_open=False)
        team = McrClubTeam.objects.create(year=2026, club=self.club, name="Alpha Team", manager_name="Manager A")
        McrClubTeamMember.objects.create(team=team, rider=self.rider, wheel=McrClubTeamMember.WHEEL_20, position=1)

        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                response = self.client.get(reverse("event:mcr-club-teams-rem-entries", kwargs={"pk": self.event.id}))

                self.assertEqual(response.status_code, 200)
                content = b"".join(response.streaming_content)

        workbook = load_workbook(BytesIO(content))
        sheet = workbook.active
        self.rider.refresh_from_db()
        self.assertEqual(sheet.cell(1, 6).value, "Team")
        self.assertEqual(sheet.cell(2, 1).value, self.event.name)
        self.assertEqual(sheet.cell(2, 5).value, self.club.team_name)
        self.assertEqual(sheet.cell(2, 6).value, "Alpha Team")
        self.assertEqual(sheet.cell(2, 10).value, self.rider.uci_id)
        self.assertEqual(sheet.cell(2, 18).value, "MČR Boys 16")
        self.assertEqual(sheet.cell(2, 19).value, self.rider.plate_display)
        self.assertEqual(sheet.cell(2, 20).value, "CHIP20")

    def test_mcr_club_teams_rem_riders_list_contains_only_team_members_with_team_name(self):
        """Na MČR družstev jde do REM seznamu jezdců jen soupiska, s názvem družstva v TEAM."""
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.save(update_fields=["type_for_ranking", "date"])
        outsider = Rider.objects.create(
            uci_id=10000000099,
            first_name="Not",
            last_name="Member",
            gender="Muž",
            date_of_birth=date(2010, 1, 1),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            plate=99,
            class_20="Boys 15",
        )
        ForeignRider.objects.create(
            uci_id=10115844151,
            first_name="Foreign",
            last_name="Rider",
            gender="Muž",
            date_of_birth=date(2010, 1, 1),
            state="SVK",
            club="SK Bratislava",
        )
        self.rider.transponder_20 = "CHIP20"
        self.rider.transponder_24 = "CHIP24"
        self.rider.save(update_fields=["transponder_20", "transponder_24"])
        team = McrClubTeam.objects.create(year=2026, club=self.club, name="Alpha Team", manager_name="Manager A")
        # Jezdec zapsaný na 20" i 24" jde do seznamu dvakrát, pokaždé pro jedno kolo.
        McrClubTeamMember.objects.create(team=team, rider=self.rider, wheel=McrClubTeamMember.WHEEL_20, position=1)
        McrClubTeamMember.objects.create(team=team, rider=self.rider, wheel=McrClubTeamMember.WHEEL_24, position=2)

        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                rem_riders = REMRiders()
                rem_riders.event = self.event
                rem_riders.create_all_riders_list()
                workbook = load_workbook(Path(media_root) / "rem_riders" / f"REM_ALL_RIDERS_FOR_RACE_ID-{self.event.id}.xlsx")

        sheet = workbook.active
        rows = list(sheet.iter_rows(min_row=2, values_only=True))
        self.assertEqual(len(rows), 2)
        self.assertEqual([row[9] for row in rows], [self.rider.uci_id, self.rider.uci_id])
        self.assertEqual([row[4] for row in rows], [self.club.team_name, self.club.team_name])
        self.assertEqual([row[5] for row in rows], ["Alpha Team", "Alpha Team"])
        self.assertNotIn(outsider.uci_id, [row[9] for row in rows])

        # Řádek pro 20" nese jen sloupce 20", řádek pro 24" jen cruiser sloupce.
        row_20, row_24 = rows
        self.assertEqual((row_20[18], row_20[19]), (self.rider.plate_display, "CHIP20"))
        self.assertEqual((row_20[20], row_20[21]), (None, None))
        self.assertEqual((row_24[20], row_24[21]), (self.rider.plate_display, "CHIP24"))
        self.assertEqual((row_24[18], row_24[19]), (None, None))

    def test_mcr_club_teams_rem_riders_list_skips_cruiser_row_for_elite_rider(self):
        """Elite jezdec 24" jet nesmí — cruiser řádek se mu do REM nezapíše."""
        self.event.type_for_ranking = "Mistrovství ČR družstev"
        self.event.date = date(2026, 6, 1)
        self.event.save(update_fields=["type_for_ranking", "date"])
        self.rider.is_elite = True
        self.rider.save(update_fields=["is_elite"])
        team = McrClubTeam.objects.create(year=2026, club=self.club, name="Elite Team", manager_name="Manager A")
        McrClubTeamMember.objects.create(team=team, rider=self.rider, wheel=McrClubTeamMember.WHEEL_20, position=1)
        McrClubTeamMember.objects.create(team=team, rider=self.rider, wheel=McrClubTeamMember.WHEEL_24, position=2)

        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                rem_riders = REMRiders()
                rem_riders.event = self.event
                with self.assertLogs("event.entry", level="WARNING"):
                    rem_riders.create_all_riders_list()
                workbook = load_workbook(Path(media_root) / "rem_riders" / f"REM_ALL_RIDERS_FOR_RACE_ID-{self.event.id}.xlsx")

        sheet = workbook.active
        rows = list(sheet.iter_rows(min_row=2, values_only=True))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][10], "E")
        self.assertEqual(rows[0][18], self.rider.plate_display)
        self.assertIsNone(rows[0][20])

    def test_rem_riders_list_keeps_team_column_empty_outside_mcr_club_teams(self):
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                rem_riders = REMRiders()
                rem_riders.event = self.event
                rem_riders.create_all_riders_list()
                workbook = load_workbook(Path(media_root) / "rem_riders" / f"REM_ALL_RIDERS_FOR_RACE_ID-{self.event.id}.xlsx")

        sheet = workbook.active
        self.assertEqual(sheet.cell(2, 10).value, self.rider.uci_id)
        self.assertIsNone(sheet.cell(2, 6).value)
        self.assertEqual(sheet.cell(2, 19).value, self.rider.plate_display)
        self.assertEqual(sheet.cell(2, 21).value, self.rider.plate_display)

    def test_bem_exports_create_missing_media_directories(self):
        from event.views.views_admin import _handle_bem_entries, _handle_bem_riders

        self.rider.is_20 = True
        self.rider.save(update_fields=["is_20"])
        Entry.objects.create(
            event=self.event,
            rider=self.rider,
            is_20=True,
            class_20="Boys 15",
            fee_20=400,
            payment_complete=True,
        )

        with tempfile.TemporaryDirectory() as base_dir:
            with override_settings(BASE_DIR=base_dir), patch(
                "event.views.views_admin.resolve_event_classes",
                return_value="Boys 15",
            ):
                bem_entries_path = Path(_handle_bem_entries(None, self.event))
                self.assertEqual(
                    bem_entries_path,
                    Path(base_dir) / "media" / "bem-files" / f"BEM_FOR_RACE_ID-{self.event.id}-{self.event.name}.xlsx",
                )
                self.assertTrue(bem_entries_path.exists())

                bem_riders_path = Path(_handle_bem_riders(None, self.event))
                self.assertEqual(
                    bem_riders_path,
                    Path(base_dir) / "media" / "riders-list" / f"RIDERS_LIST_FOR_RACE_ID-{self.event.id}.xlsx",
                )
                self.assertTrue(bem_riders_path.exists())


class EntryForeignAdminTests(TestCase):
    def test_foreign_rider_link_handles_non_numeric_uci_id(self):
        entry = EntryForeign.objects.create(
            transaction_id="sess_invalid_uci",
            first_name="Foreign",
            last_name="Broken",
            uci_id="TEMP-UNKNOWN",
            gender="Muž",
            nationality="GER",
            club="Foreign Club",
            transponder="TR-20",
            is_20=True,
            class_20="Boys 15",
            fee_20=400,
            payment_complete=True,
        )

        admin_instance = EntryForeignAdmin(EntryForeign, admin.site)

        self.assertEqual(entry.uci_id, "")
        self.assertEqual(admin_instance.foreign_rider_link(entry), "Bez UCI ID")

    def test_changelist_renders_with_invalid_uci_id(self):
        staff_user = User.objects.create_user(
            first_name="Admin",
            last_name="Foreign",
            username="foreign_admin",
            email="foreign_admin@example.com",
            password="StrongPass123!",
        )
        staff_user.is_staff = True
        staff_user.is_superuser = True
        staff_user.save(update_fields=["is_staff", "is_superuser"])
        EntryForeign.objects.create(
            transaction_id="sess_invalid_uci_page",
            first_name="Foreign",
            last_name="Broken",
            uci_id="TEMP-UNKNOWN",
            gender="Muž",
            nationality="GER",
            club="Foreign Club",
            transponder="TR-24",
            is_24=True,
            class_24="Men 17-24",
            fee_24=400,
            payment_complete=True,
        )

        request = RequestFactory().get("/bmx-admin/event/entryforeign/")
        request.user = staff_user

        response = EntryForeignAdmin(EntryForeign, admin.site).changelist_view(request)
        response.render()

        self.assertEqual(response.status_code, 200)

    def test_changelist_renders_entry_waiting_for_stripe_refund(self):
        staff_user = User.objects.create_user(
            first_name="Admin",
            last_name="Refund",
            username="foreign_refund_admin",
            email="foreign_refund_admin@example.com",
            password="StrongPass123!",
        )
        staff_user.is_staff = True
        staff_user.is_superuser = True
        staff_user.save(update_fields=["is_staff", "is_superuser"])
        EntryForeign.objects.create(
            transaction_id="sess_waiting_for_refund",
            first_name="Foreign",
            last_name="Refund",
            gender="Muž",
            nationality="GER",
            club="Foreign Club",
            transponder="TR-20",
            is_20=True,
            class_20="Boys 15",
            fee_20=400,
            payment_complete=True,
            checkout=True,
        )
        request = RequestFactory().get("/bmx-admin/event/entryforeign/")
        request.user = staff_user

        response = EntryForeignAdmin(EntryForeign, admin.site).changelist_view(request)
        response.render()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "čeká")


class EntryAdminActionTests(TestCase):
    def setUp(self):
        self.staff_user = User.objects.create_user(
            first_name="Admin",
            last_name="Checkout",
            username="checkout_admin",
            email="checkout_admin@example.com",
            password="StrongPass123!",
        )
        self.staff_user.is_active = True
        self.staff_user.is_staff = True
        self.staff_user.is_superuser = True
        self.staff_user.save(update_fields=["is_active", "is_staff", "is_superuser"])

        self.club = Club.objects.create(team_name="Checkout Admin Club")
        self.event = Event.objects.create(
            name="Checkout Admin Race",
            date=date.today() + timedelta(days=10),
            organizer=self.club,
            reg_open=False,
            type_for_ranking="Volný závod",
        )
        self.rider = Rider.objects.create(
            uci_id=10000012345,
            first_name="Admin",
            last_name="Rider",
            gender="Muž",
            date_of_birth=date(2010, 1, 1),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            class_20="Boys 15",
        )
        self.entry = Entry.objects.create(
            user=self.staff_user,
            event=self.event,
            rider=self.rider,
            is_20=True,
            class_20="Boys 15",
            fee_20=400,
            payment_complete=True,
        )

    def test_admin_checkout_action_shows_confirmation_page(self):
        self.client.force_login(self.staff_user)

        response = self.client.post(
            reverse("admin:event_entry_changelist"),
            {
                "action": "mark_checkout_with_refund",
                ACTION_CHECKBOX_NAME: [str(self.entry.pk)],
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Potvrzení vrácení startovného")
        self.assertContains(response, self.rider.last_name)

    def test_admin_entry_change_page_loads_for_existing_entry(self):
        self.client.force_login(self.staff_user)

        response = self.client.get(reverse("admin:event_entry_change", args=[self.entry.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "transaction_date")

    def test_admin_checkout_action_confirmation_applies_refund(self):
        self.client.force_login(self.staff_user)

        response = self.client.post(
            reverse("admin:event_entry_changelist"),
            {
                "action": "mark_checkout_with_refund",
                "apply": "yes",
                ACTION_CHECKBOX_NAME: [str(self.entry.pk)],
            },
            follow=True,
        )

        self.entry.refresh_from_db()
        refund = CreditTransaction.objects.get(
            kind=CreditTransaction.Kind.CHECKOUT_REFUND,
            source_entry=self.entry,
        )
        audit = EntryAuditLog.objects.filter(entry=self.entry).latest("created_at")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.entry.checkout)
        self.assertEqual(refund.amount, 400)
        self.assertEqual(audit.source, "admin_action")
        self.assertEqual(audit.actor_id, self.staff_user.id)

    def test_admin_unmark_checkout_action_confirmation_removes_refund(self):
        self.client.force_login(self.staff_user)
        self.entry.checkout = True
        self.entry.save(update_fields=["checkout"])

        response = self.client.post(
            reverse("admin:event_entry_changelist"),
            {
                "action": "unmark_checkout_and_remove_refund",
                "apply": "yes",
                ACTION_CHECKBOX_NAME: [str(self.entry.pk)],
            },
            follow=True,
        )

        self.entry.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.entry.checkout)
        self.assertFalse(
            CreditTransaction.objects.filter(
                kind=CreditTransaction.Kind.CHECKOUT_REFUND,
                source_entry=self.entry,
            ).exists()
        )

    def test_admin_checkout_action_skips_invalid_entries_with_warning(self):
        self.client.force_login(self.staff_user)
        unpaid_entry = Entry.objects.create(
            user=self.staff_user,
            event=self.event,
            rider=self.rider,
            is_24=True,
            class_24="Cruiser",
            fee_24=250,
            payment_complete=False,
        )

        response = self.client.post(
            reverse("admin:event_entry_changelist"),
            {
                "action": "mark_checkout_with_refund",
                "apply": "yes",
                ACTION_CHECKBOX_NAME: [str(unpaid_entry.pk)],
            },
            follow=True,
        )

        unpaid_entry.refresh_from_db()
        messages = [message.message for message in get_messages(response.wsgi_request)]

        self.assertEqual(response.status_code, 200)
        self.assertFalse(unpaid_entry.checkout)
        self.assertIn("Checkout byl zapnut u 0 registrací.", messages)
        self.assertIn("1 registrací bylo přeskočeno kvůli nevalidnímu stavu.", messages)

    def test_entry_admin_detail_shows_refund_summary(self):
        self.entry.checkout = True
        self.entry.save(update_fields=["checkout"])
        admin_instance = admin.site._registry[Entry]

        summary = admin_instance.checkout_refund_summary(self.entry)

        self.assertIn("Částka:", str(summary))
        self.assertIn("400", str(summary))
        self.assertIn("Vrácení startovného za závod", str(summary))

    def test_entry_admin_detail_shows_checkout_audit_timeline(self):
        apply_entry_checkout(
            self.entry,
            checkout=True,
            actor=self.staff_user,
            source="admin_action",
            note="bulk action test",
        )
        admin_instance = admin.site._registry[Entry]

        timeline = admin_instance.checkout_audit_timeline(self.entry)

        self.assertIn("Změna checkout", str(timeline))
        self.assertIn("bulk action test", str(timeline))


class EventAdminAuditPanelTests(TestCase):
    def setUp(self):
        self.staff_user = User.objects.create_user(
            first_name="Event",
            last_name="Admin",
            username="event_audit_admin",
            email="event_audit_admin@example.com",
            password="StrongPass123!",
        )
        self.staff_user.is_active = True
        self.staff_user.is_staff = True
        self.staff_user.is_superuser = True
        self.staff_user.save(update_fields=["is_active", "is_staff", "is_superuser"])

        self.club = Club.objects.create(team_name="Event Audit Club")
        self.event = Event.objects.create(
            name="Event Audit Race",
            date=date.today() + timedelta(days=10),
            organizer=self.club,
            reg_open=False,
            type_for_ranking="Volný závod",
        )
        self.rider = Rider.objects.create(
            uci_id=10000112345,
            first_name="Audit",
            last_name="Rider",
            gender="Muž",
            date_of_birth=date(2010, 1, 1),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            class_20="Boys 15",
        )
        self.entry = Entry.objects.create(
            user=self.staff_user,
            event=self.event,
            rider=self.rider,
            is_20=True,
            class_20="Boys 15",
            fee_20=400,
            payment_complete=True,
        )

    def test_event_admin_add_form_renders_and_creates_event(self):
        """Formulář „Přidat závod" padal na FieldError (500), protože časová
        razítka souborů (auto_now_add) byla ve fieldsetech, ale readonly jen
        u existujícího závodu (7. 12. 2026)."""
        self.client.force_login(self.staff_user)
        url = reverse("admin:event_event_add")
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        form = response.context["adminform"].form
        data = {}
        for name, field in form.fields.items():
            value = form[name].value()
            if value is None or hasattr(value, "read"):
                continue
            data[name] = value
        for formset in response.context["inline_admin_formsets"]:
            prefix = formset.formset.prefix
            data[f"{prefix}-TOTAL_FORMS"] = 0
            data[f"{prefix}-INITIAL_FORMS"] = 0
        data.update({
            "name": "Kalendář 2027 – test",
            "date": "2027-05-01",
            "organizer": self.club.pk,
            "type_for_ranking": "Český pohár",
        })
        data = {k: ("on" if v is True else v) for k, v in data.items() if v is not False}
        response = self.client.post(url, data)
        if response.status_code != 302:
            chyby = [response.context["adminform"].form.errors] + [
                (f.formset.prefix, f.formset.errors, f.formset.non_form_errors())
                for f in response.context["inline_admin_formsets"]
            ]
            self.fail(chyby)
        self.assertTrue(Event.objects.filter(name="Kalendář 2027 – test", date=date(2027, 5, 1)).exists())

    def test_event_admin_refund_summary_counts_event_refunds(self):
        apply_entry_checkout(
            self.entry,
            checkout=True,
            actor=self.staff_user,
            source="admin_action",
            note="event audit",
        )
        admin_instance = admin.site._registry[Event]

        summary = admin_instance.event_refund_summary(self.event)

        self.assertIn("Počet refundů:", str(summary))
        self.assertIn("1", str(summary))
        self.assertIn("400", str(summary))

    def test_event_admin_timeline_shows_event_checkout_audit(self):
        apply_entry_checkout(
            self.entry,
            checkout=True,
            actor=self.staff_user,
            source="admin_action",
            note="event audit timeline",
        )
        admin_instance = admin.site._registry[Event]

        timeline = admin_instance.event_checkout_audit_timeline(self.event)

        self.assertIn("Audit Rider", str(timeline))
        self.assertIn("Změna checkout", str(timeline))
        self.assertIn("event audit timeline", str(timeline))

    def test_event_admin_timeline_escapes_user_controlled_content(self):
        payload = '<img src=x onerror=alert(1)>'
        EntryAuditLog.objects.create(
            entry=self.entry,
            actor=self.staff_user,
            action=EntryAuditLog.Action.CHECKOUT_CHANGED,
            source=payload,
            note=payload,
            rider_name_snapshot=payload,
        )
        admin_instance = admin.site._registry[Event]

        rendered = str(admin_instance.event_checkout_audit_timeline(self.event))

        self.assertNotIn(payload, rendered)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", rendered)

    def test_event_admin_results_quality_overview_counts_data_issues(self):
        Result.objects.create(
            event=self.event,
            rider=None,
            date=self.event.date,
            event_type="Volný závod",
            organizer=self.club.team_name,
            category="",
            points=0,
            marked_20=True,
        )
        admin_instance = admin.site._registry[Event]

        overview = admin_instance.results_quality_overview(self.event)

        self.assertIn("Bez navázaného jezdce:", str(overview))
        self.assertIn("Bez kategorie:", str(overview))
        self.assertIn("Bodovaných závodních řádků s 0 body:", str(overview))

    def test_event_admin_public_links_include_results_and_admin_results(self):
        admin_instance = admin.site._registry[Event]

        links = admin_instance.public_links(self.event)

        self.assertIn(reverse("event:event-detail", args=[self.event.pk]), str(links))
        self.assertIn(reverse("event:results", args=[self.event.pk]), str(links))
        self.assertIn(reverse("admin:event_result_changelist"), str(links))


class ResultAdminSearchTests(TestCase):
    def setUp(self):
        self.staff_user = User.objects.create_user(
            first_name="Result",
            last_name="Admin",
            username="result_search_admin",
            email="result_search_admin@example.com",
            password="StrongPass123!",
        )
        self.staff_user.is_active = True
        self.staff_user.is_staff = True
        self.staff_user.is_superuser = True
        self.staff_user.save(update_fields=["is_active", "is_staff", "is_superuser"])

        self.club = Club.objects.create(team_name="Result Search Club")
        self.event = Event.objects.create(
            name="Result Search Race",
            date=date.today() + timedelta(days=10),
            organizer=self.club,
            reg_open=False,
            type_for_ranking="Volný závod",
        )
        self.rider = Rider.objects.create(
            uci_id=10000212345,
            first_name="Tomáš",
            last_name="Jenyš",
            gender="Muž",
            date_of_birth=date(2010, 1, 1),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            class_20="Boys 15",
        )
        Result.objects.create(
            event=self.event,
            rider=self.rider,
            date=self.event.date,
            first_name="Tomáš",
            last_name="Jenyš",
            event_type="Volný závod",
        )

    def test_searching_results_by_rider_name_does_not_500(self):
        self.client.force_login(self.staff_user)

        response = self.client.get(reverse("admin:event_result_changelist"), {"q": "Jenyš"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Jenyš")


class ExportEventResultsToCcfTests(TestCase):
    """U Českého poháru se umístění pro API ČSC počítá ve vlastní kategorii jezdce,
    nikoliv ve sloučené kategorii, ve které reálně závodil."""

    def setUp(self):
        self.staff_user = User.objects.create_user(
            first_name="Export",
            last_name="Admin",
            username="export_ccf_admin",
            email="export_ccf_admin@example.com",
            password="StrongPass123!",
        )
        self.staff_user.is_active = True
        self.staff_user.is_staff = True
        self.staff_user.is_superuser = True
        self.staff_user.save(update_fields=["is_active", "is_staff", "is_superuser"])

        self.club = Club.objects.create(team_name="Export CCF Club")
        self.event = Event.objects.create(
            name="Český pohár Export Test",
            date=date.today() + timedelta(days=10),
            organizer=self.club,
            reg_open=False,
            type_for_ranking="Český pohár",
            ccf_id=123,
        )

        # class_20 se přepočítává podle věku (pre_save signál), proto se odvozuje
        # z data narození: rok narození = aktuální rok - věk.
        current_year = date.today().year

        def make_rider(uci_id, first_name, age):
            return Rider.objects.create(
                uci_id=uci_id,
                first_name=first_name,
                last_name="Testovací",
                gender="Žena",
                date_of_birth=date(current_year - age, 1, 1),
                club=self.club,
                is_active=True,
                is_approved=True,
                valid_licence=True,
            )

        self.rider_g11 = make_rider(10000300001, "Denisa", 11)
        self.rider_g12_first = make_rider(10000300002, "Zoe", 12)
        self.rider_g12_second = make_rider(10000300003, "Aneta", 12)

        # Sloučená kategorie "Girls 11-12" — Denisa (G11) skončí celkově 13.,
        # ale je jedinou G11 jezdkyní, takže ve své kategorii vyhrává (1.).
        Result.objects.create(
            event=self.event, rider=self.rider_g11, date=self.event.date,
            first_name=self.rider_g11.first_name, last_name=self.rider_g11.last_name,
            event_type="Český pohár", category="Girls 11-12", place=13, is_20=True,
        )
        Result.objects.create(
            event=self.event, rider=self.rider_g12_first, date=self.event.date,
            first_name=self.rider_g12_first.first_name, last_name=self.rider_g12_first.last_name,
            event_type="Český pohár", category="Girls 11-12", place=1, is_20=True,
        )
        Result.objects.create(
            event=self.event, rider=self.rider_g12_second, date=self.event.date,
            first_name=self.rider_g12_second.first_name, last_name=self.rider_g12_second.last_name,
            event_type="Český pohár", category="Girls 11-12", place=6, is_20=True,
        )

    def _export(self):
        self.client.force_login(self.staff_user)
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                with patch("event.views.views_admin.get_api_token", return_value="fake-token") as token_mock, \
                        patch("event.views.views_admin.requests.post") as post_mock:
                    response = self.client.get(
                        reverse("event:export_event_results", kwargs={"event_id": self.event.id})
                    )
        return response, token_mock, post_mock

    def test_results_use_rank_within_own_category_not_merged_category(self):
        response, _token_mock, post_mock = self._export()

        self.assertEqual(response.status_code, 200)
        payload = post_mock.call_args.kwargs["json"]
        by_uci = {item["uciid"]: item for item in payload}

        # Denisa (G11) byla 13. ve sloučené kategorii, ale ve své (G11) je jediná -> 1.
        self.assertEqual(by_uci[str(self.rider_g11.uci_id)]["category"], "G 11")
        self.assertEqual(by_uci[str(self.rider_g11.uci_id)]["rank"], 1)
        self.assertEqual(by_uci[str(self.rider_g11.uci_id)]["result"], "1")
        self.assertEqual(by_uci[str(self.rider_g11.uci_id)]["sortOrder"], 1)

        # Zoe (G12) byla celkově 1. a v G12 je také 1.
        self.assertEqual(by_uci[str(self.rider_g12_first.uci_id)]["category"], "G 12")
        self.assertEqual(by_uci[str(self.rider_g12_first.uci_id)]["rank"], 1)

        # Aneta (G12) byla celkově 6., ale v G12 je 2. (za Zoe).
        self.assertEqual(by_uci[str(self.rider_g12_second.uci_id)]["category"], "G 12")
        self.assertEqual(by_uci[str(self.rider_g12_second.uci_id)]["rank"], 2)

    def test_results_grouped_by_classes_and_fees_like_across_age_categories(self):
        """Pokud classes_and_fees_like slučuje různé věkové kategorie do jedné
        vypsané kategorie (např. G13+G14+G15 -> "Girls 13-15"), počítá se
        pořadí společně za tuto vypsanou kategorii, nikoliv samostatně podle
        věkového API kódu (G 13 / G 14 / G 15)."""
        self.event.classes_and_fees_like = EntryClasses.objects.create(
            event_name="2026 Český pohár",
            girls_13="Girls 13-15",
            girls_14="Girls 13-15",
            girls_15="Girls 13-15",
        )
        self.event.save(update_fields=["classes_and_fees_like"])

        current_year = date.today().year

        def make_rider(uci_id, first_name, age):
            return Rider.objects.create(
                uci_id=uci_id,
                first_name=first_name,
                last_name="Testovací",
                gender="Žena",
                date_of_birth=date(current_year - age, 1, 1),
                club=self.club,
                is_active=True,
                is_approved=True,
                valid_licence=True,
            )

        rider_g13 = make_rider(10000300011, "Tereza", 13)
        rider_g14 = make_rider(10000300012, "Adela", 14)
        rider_g15 = make_rider(10000300013, "Klara", 15)

        # Sloučená kategorie "Boys 13-14" - všechny tři jezdkyně závodily
        # společně s chlapci, jejich umístění (place) odráží pořadí v této
        # sloučené kategorii.
        Result.objects.create(
            event=self.event, rider=rider_g13, date=self.event.date,
            first_name=rider_g13.first_name, last_name=rider_g13.last_name,
            event_type="Český pohár", category="Boys 13-14", place=5, is_20=True,
        )
        Result.objects.create(
            event=self.event, rider=rider_g14, date=self.event.date,
            first_name=rider_g14.first_name, last_name=rider_g14.last_name,
            event_type="Český pohár", category="Boys 13-14", place=2, is_20=True,
        )
        Result.objects.create(
            event=self.event, rider=rider_g15, date=self.event.date,
            first_name=rider_g15.first_name, last_name=rider_g15.last_name,
            event_type="Český pohár", category="Boys 13-14", place=8, is_20=True,
        )

        response, _token_mock, post_mock = self._export()

        self.assertEqual(response.status_code, 200)
        payload = post_mock.call_args.kwargs["json"]
        by_uci = {item["uciid"]: item for item in payload}

        # Odesílaná kategorie je vždy kód ČSC (G 13 / G 14 / G 15) — portál
        # ČSC vypsaný název kategorie závodu ("Girls 13-15") nezná.
        self.assertEqual(by_uci[str(rider_g13.uci_id)]["category"], "G 13")
        self.assertEqual(by_uci[str(rider_g14.uci_id)]["category"], "G 14")
        self.assertEqual(by_uci[str(rider_g15.uci_id)]["category"], "G 15")

        # Pořadí se počítá společně za vypsanou kategorii "Girls 13-15"
        # (classes_and_fees_like), podle dosaženého place ve sloučené
        # kategorii "Boys 13-14": Adela (2.) -> 1., Tereza (5.) -> 2.,
        # Klara (8.) -> 3.
        self.assertEqual(by_uci[str(rider_g14.uci_id)]["rank"], 1)
        self.assertEqual(by_uci[str(rider_g13.uci_id)]["rank"], 2)
        self.assertEqual(by_uci[str(rider_g15.uci_id)]["rank"], 3)

    def test_mcr_druzstev_ranks_within_csc_category_code(self):
        """Na MČR družstev se pořadí přepočítá v rámci kódu kategorie ČSC,
        i když existuje classes_and_fees_like — G11 jezdkyně 13. ve sloučené
        třídě je jediná G 11, takže 1.; G12 (1. a 6.) -> 1. a 2."""
        self.event.type_for_ranking = EventType.MCR_DRUZSTEV
        self.event.classes_and_fees_like = EntryClasses.objects.create(
            event_name="2026 MČR družstev",
            girls_11="Girls 11-12",
            girls_12="Girls 11-12",
        )
        self.event.save(update_fields=["type_for_ranking", "classes_and_fees_like"])

        response, _token_mock, post_mock = self._export()

        self.assertEqual(response.status_code, 200)
        by_uci = {item["uciid"]: item for item in post_mock.call_args.kwargs["json"]}
        self.assertEqual(by_uci[str(self.rider_g11.uci_id)]["category"], "G 11")
        self.assertEqual(by_uci[str(self.rider_g11.uci_id)]["rank"], 1)
        self.assertEqual(by_uci[str(self.rider_g11.uci_id)]["sortOrder"], 1)
        self.assertEqual(by_uci[str(self.rider_g12_first.uci_id)]["rank"], 1)
        self.assertEqual(by_uci[str(self.rider_g12_second.uci_id)]["rank"], 2)

    def test_volny_zavod_keeps_raw_place(self):
        """Mimo Český pohár a MČR družstev se place posílá beze změny."""
        self.event.type_for_ranking = EventType.VOLNY_ZAVOD
        self.event.save(update_fields=["type_for_ranking"])

        response, _token_mock, post_mock = self._export()

        self.assertEqual(response.status_code, 200)
        by_uci = {item["uciid"]: item for item in post_mock.call_args.kwargs["json"]}
        self.assertEqual(by_uci[str(self.rider_g11.uci_id)]["rank"], 13)
        self.assertEqual(by_uci[str(self.rider_g12_second.uci_id)]["rank"], 6)


class FinanceAdminAuditTests(TestCase):
    def setUp(self):
        self.staff_user = User.objects.create_user(
            first_name="Finance",
            last_name="Auditor",
            username="finance_auditor",
            email="finance_auditor@example.com",
            password="StrongPass123!",
        )
        self.staff_user.is_active = True
        self.staff_user.is_staff = True
        self.staff_user.is_superuser = True
        self.staff_user.save(update_fields=["is_active", "is_staff", "is_superuser"])

        self.user = User.objects.create_user(
            first_name="Target",
            last_name="User",
            username="finance_target",
            email="finance_target@example.com",
            password="StrongPass123!",
        )
        self.user.is_active = True
        self.user.save(update_fields=["is_active"])

        self.club = Club.objects.create(team_name="Finance Audit Club")
        self.event = Event.objects.create(
            name="Finance Audit Race",
            date=date.today() + timedelta(days=10),
            organizer=self.club,
            reg_open=False,
            type_for_ranking="Volný závod",
        )
        self.rider = Rider.objects.create(
            uci_id=10000098765,
            first_name="Finance",
            last_name="Rider",
            gender="Muž",
            date_of_birth=date(2010, 1, 1),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            class_20="Boys 15",
        )
        self.entry = Entry.objects.create(
            user=self.user,
            event=self.event,
            rider=self.rider,
            is_20=True,
            class_20="Boys 15",
            fee_20=400,
            payment_complete=True,
        )

    def test_credit_transaction_admin_writes_persistent_audit_log(self):
        request = RequestFactory().post("/bmx-admin/event/credittransaction/")
        request.user = self.staff_user
        admin_instance = CreditTransactionAdmin(CreditTransaction, admin.site)

        credit = CreditTransaction(
            user=self.user,
            amount=500,
            payment_intent="manual topup",
            kind=CreditTransaction.Kind.TOPUP,
            payment_complete=True,
        )
        admin_instance.save_model(
            request,
            credit,
            SimpleNamespace(changed_data=["amount", "payment_complete"]),
            change=False,
        )

        audit = FinanceAuditLog.objects.get(target_model="CreditTransaction", target_object_id=credit.pk)
        self.assertEqual(audit.action, FinanceAuditLog.Action.CREATED)
        self.assertEqual(audit.actor_id, self.staff_user.id)
        self.assertEqual(audit.target_user_id_snapshot, self.user.id)
        self.assertEqual(audit.amount_snapshot, 500)
        self.assertEqual(audit.transaction_kind_snapshot, CreditTransaction.Kind.TOPUP)

    def test_credit_transaction_admin_marks_checkout_refund_as_readonly(self):
        refund = CreditTransaction.objects.create(
            user=self.user,
            source_entry=self.entry,
            amount=400,
            payment_complete=True,
            payment_intent=f"Vrácení startovného za závod {self.event.name}",
            kind=CreditTransaction.Kind.CHECKOUT_REFUND,
        )
        admin_instance = CreditTransactionAdmin(CreditTransaction, admin.site)

        readonly_fields = admin_instance.get_readonly_fields(None, refund)

        self.assertIn("amount", readonly_fields)
        self.assertIn("payment_intent", readonly_fields)
        self.assertIn("source_entry", readonly_fields)

    def test_credit_transaction_admin_disallows_deleting_checkout_refund(self):
        refund = CreditTransaction.objects.create(
            user=self.user,
            source_entry=self.entry,
            amount=400,
            payment_complete=True,
            payment_intent=f"Vrácení startovného za závod {self.event.name}",
            kind=CreditTransaction.Kind.CHECKOUT_REFUND,
        )
        request = RequestFactory().post("/bmx-admin/event/credittransaction/")
        request.user = self.staff_user
        admin_instance = CreditTransactionAdmin(CreditTransaction, admin.site)

        self.assertFalse(admin_instance.has_delete_permission(request, refund))

    def test_manual_credit_transaction_updates_user_credit_balance(self):
        self.assertEqual(self.user.credit, 0)

        CreditTransaction.objects.create(
            user=self.user,
            amount=500,
            payment_intent="Manual topup",
            kind=CreditTransaction.Kind.TOPUP,
            payment_complete=True,
        )

        self.user.refresh_from_db()
        self.assertEqual(self.user.credit, 500)

    def test_debet_transaction_admin_delete_writes_persistent_audit_log(self):
        request = RequestFactory().post("/bmx-admin/event/debettransaction/")
        request.user = self.staff_user
        admin_instance = DebetTransactionAdmin(DebetTransaction, admin.site)

        debet = DebetTransaction.objects.create(
            user=self.user,
            entry=self.entry,
            amount=400,
            payment_valid=True,
        )

        admin_instance.delete_model(request, debet)

        audit = FinanceAuditLog.objects.get(target_model="DebetTransaction", target_object_id=debet.pk)
        self.assertEqual(audit.action, FinanceAuditLog.Action.DELETED)
        self.assertEqual(audit.actor_id, self.staff_user.id)
        self.assertEqual(audit.amount_snapshot, 400)
        self.assertEqual(audit.payment_valid_snapshot, True)


class RemResultsImportTests(TestCase):
    def setUp(self):
        self.club = Club.objects.create(team_name="Import Club")
        self.event = Event.objects.create(
            name="REM Import Race",
            date=date(2025, 4, 13),
            organizer=self.club,
            reg_open=False,
            type_for_ranking="Český pohár",
        )
        self.rider = Rider.objects.create(
            uci_id=10125224253,
            first_name="Simon",
            last_name="Aksamit",
            gender="Muž",
            date_of_birth=date(2009, 8, 2),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            class_20="Boys 15",
            class_24="Boys 15 and 16",
        )

    def test_import_file_creates_only_results(self):
        rem_tsv = "\t".join(
            [
                "EVENT_NAME", "FIRST_NAME", "LAST_NAME", "CLUB", "CLASS", "REGISTRATION_CLASS", "TEAM", "SEX",
                "BIRTHDATE", "MAIL", "TYPE", "LICENCE_TYPE", "UCIID", "UCIID_EXP_DATE", "INTERNAL_IDENT", "STATUS",
                "PLATE", "TRANSPONDER", "ENTRY_PAYED", "PAYMENT_AMOUNT", "ADMIN_FEE", "TRANSPONDER_HIRE_PRICE",
                "TRANSPONDER_HIRE_FLAG", "PAYMENT_CURR", "PAYMENT_TYPE", "CLASS_RANKING", "MOTO1_GATE", "MOTO1_LANE",
                "MOTO1_PLACE", "MOTO1_RACE_POINTS", "MOTO1_MOTO_POINTS", "MOTO1_HILL_TIME", "MOTO1_INTER2_TIME", "MOTO1_TIME", "MOTO2_GATE", "MOTO2_LANE",
                "MOTO2_PLACE", "MOTO2_RACE_POINTS", "MOTO2_MOTO_POINTS", "MOTO2_TIME", "FINAL_SUBTYPE", "FINAL_GATE",
                "FINAL_LANE", "FINAL_PLACE", "FINAL_RACE_POINTS", "FINAL_MOTO_POINTS", "FINAL_INTER2_TIME", "FINAL_TIME", "F2_GATE",
                "F2_LANE", "F2_PLACE", "F2_RACE_POINTS", "F2_MOTO_POINTS", "F2_HILL_TIME", "F2_INTER2_TIME", "F2_TIME",
            ]
        )
        rem_row = "\t".join(
            [
                "2. zavod SAZKA Ceskeho poharu", "Simon", "Aksamit", "Import Club", "Boys 15-16", "Boys 15-16", "",
                "M", "02-08-2009", "simon@example.com", "C", "U", "10125224253", "31-12-2025", "", "S", "868",
                "HW-43726", "X", "500.00", "0.00", "0.00", "false", "CZK", "P", "7", "40", "1", "1st", "8", "1", "1.921",
                "12.441", "29.224", "83", "7", "2nd", "7", "2", "29.753", "A", "11", "3", "7th", "10", "7", "12.883",
                "30.798", "18", "4", "2nd", "0", "2", "1.877", "12.517", "29.446",
            ]
        )

        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as handle:
            handle.write(rem_tsv)
            handle.write("\n")
            handle.write(rem_row)
            handle.write("\n")
            file_path = handle.name

        try:
            stats = SetResults.import_file(self.event.id, file_path)
        finally:
            os.unlink(file_path)

        result = Result.objects.get(event=self.event, rider=self.rider)
        self.assertEqual(result.place, 7)
        self.assertEqual(result.points, 75)
        self.assertFalse(RaceRun.objects.filter(result=result).exists())
        self.assertEqual(stats["rows"], 1)
        self.assertEqual(stats["imported"], 1)
        self.assertEqual(stats["skipped"], 0)
        self.assertEqual(stats["errors"], 0)


class RemResultsValidationTests(TestCase):
    """Nedokončený upload REM souboru se musí poznat, ne mlčky naimportovat."""

    HEADER = "\t".join(["EVENT_NAME", "FIRST_NAME", "LAST_NAME", "CLASS", "UCIID", "CLASS_RANKING"])
    ROW = "\t".join(["Race", "Simon", "Aksamit", "Boys 15-16", "10125224253", "7"])

    def test_accepts_complete_file(self):
        text = f"{self.HEADER}\r\n{self.ROW}\r\n"
        self.assertEqual(validate_rem_results_bytes(text.encode("utf-8")), text)

    def test_rejects_truncated_last_row(self):
        # Přerušený upload končí uprostřed řádku — méně sloupců než hlavička.
        raw = f"{self.HEADER}\r\n{self.ROW}\r\nRace\tSimon\tAks".encode()
        with self.assertRaises(RemResultsFileError) as ctx:
            validate_rem_results_bytes(raw)
        self.assertIn("nedokončený", str(ctx.exception))

    def test_rejects_file_without_trailing_newline(self):
        raw = f"{self.HEADER}\r\n{self.ROW}".encode()
        with self.assertRaises(RemResultsFileError) as ctx:
            validate_rem_results_bytes(raw)
        self.assertIn("koncem řádku", str(ctx.exception))

    def test_rejects_empty_file(self):
        with self.assertRaises(RemResultsFileError):
            validate_rem_results_bytes(b"")

    def test_rejects_header_only_file(self):
        with self.assertRaises(RemResultsFileError) as ctx:
            validate_rem_results_bytes(f"{self.HEADER}\r\n".encode())
        self.assertIn("jen hlavičku", str(ctx.exception))

    def test_rejects_file_without_result_columns(self):
        header = "\t".join(["EVENT_NAME", "FIRST_NAME", "LAST_NAME", "CLASS"])
        raw = f"{header}\r\nRace\tSimon\tAksamit\tBoys 15-16\r\n".encode()
        with self.assertRaises(RemResultsFileError) as ctx:
            validate_rem_results_bytes(raw)
        self.assertIn("CLASS_RANKING", str(ctx.exception))

    def test_rejects_non_utf8_file(self):
        raw = f"{self.HEADER}\r\n{self.ROW}\r\n".encode("cp1250").replace(b"Simon", b"Sim\xf3n")
        with self.assertRaises(RemResultsFileError) as ctx:
            validate_rem_results_bytes(raw)
        self.assertIn("UTF-8", str(ctx.exception))

    def test_accepts_utf8_bom(self):
        text = f"{self.HEADER}\r\n{self.ROW}\r\n"
        self.assertEqual(validate_rem_results_bytes(text.encode("utf-8-sig")), text)


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class RemResultsUploadViewTests(TestCase):
    """Nahrání TXT výsledků v administraci závodu."""

    HEADER = "\t".join(
        ["EVENT_NAME", "FIRST_NAME", "LAST_NAME", "CLUB", "CLASS", "UCIID", "CLASS_RANKING"]
    )
    ROW = "\t".join(["Race", "Czech", "Rider", "Upload Club", "Boys 15-16", "10000000011", "3"])

    def setUp(self):
        self.staff_user = User.objects.create_user(
            first_name="Admin",
            last_name="Tester",
            username="upload_tester",
            email="upload_tester@example.com",
            password="StrongPass123!",
        )
        self.staff_user.is_active = True
        self.staff_user.is_staff = True
        self.staff_user.save()
        self.client.force_login(self.staff_user)

        self.club = Club.objects.create(team_name="Upload Club")
        self.event = Event.objects.create(
            name="Upload Race",
            date=date(2025, 5, 10),
            organizer=self.club,
            reg_open=False,
            type_for_ranking=EventType.CESKY_POHAR,
        )
        self.rider = Rider.objects.create(
            uci_id=10000000011,
            first_name="Czech",
            last_name="Rider",
            gender="Muž",
            date_of_birth=date(2010, 1, 1),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            class_20="Boys 15",
        )
        self.url = reverse("event:event-admin", kwargs={"pk": self.event.pk})

    def _post(self, content):
        return self.client.post(
            self.url,
            {
                "btn-upload-txt": "txt",
                "result-file-txt": SimpleUploadedFile("results.txt", content, content_type="text/plain"),
            },
            follow=True,
        )

    @patch("event.views.views_admin.SetResults.import_file", wraps=SetResults.import_file)
    def test_truncated_upload_is_rejected_before_import(self, import_file_mock):
        response = self._post(f"{self.HEADER}\r\n{self.ROW}\r\nRace\tCzech\tRid".encode())

        self.assertEqual(response.status_code, 200)
        import_file_mock.assert_not_called()
        self.event.refresh_from_db()
        self.assertFalse(self.event.rem_results)
        self.assertFalse(Result.objects.filter(event=self.event).exists())
        self.assertTrue(
            any("nedokončený" in str(m) for m in response.context["messages"]),
            [str(m) for m in response.context["messages"]],
        )

    def test_complete_upload_imports_and_reports_counts(self):
        response = self._post(f"{self.HEADER}\r\n{self.ROW}\r\n".encode())

        self.assertEqual(response.status_code, 200)
        self.event.refresh_from_db()
        self.assertTrue(self.event.rem_results)
        self.assertEqual(Result.objects.filter(event=self.event).count(), 1)
        self.assertTrue(
            any("Nahráno 1 výsledků" in str(m) for m in response.context["messages"]),
            [str(m) for m in response.context["messages"]],
        )

    def test_repeated_upload_replaces_previous_results_and_file(self):
        """Nahrání jde opakovat a nová sada tu původní nahradí, ne zdvojí."""
        self._post(f"{self.HEADER}\r\n{self.ROW}\r\n".encode())
        self.event.refresh_from_db()
        first_path = self.event.rem_results.path
        first_result = Result.objects.get(event=self.event)

        second_row = "\t".join(["Race", "Czech", "Rider", "Upload Club", "Boys 15-16", "10000000011", "1"])
        response = self._post(f"{self.HEADER}\r\n{second_row}\r\n".encode())

        self.assertEqual(response.status_code, 200)
        self.event.refresh_from_db()
        results = Result.objects.filter(event=self.event)
        self.assertEqual(results.count(), 1)
        self.assertNotEqual(results.first().pk, first_result.pk)
        self.assertNotEqual(self.event.rem_results.path, first_path)
        self.assertFalse(os.path.exists(first_path))
        self.assertTrue(os.path.exists(self.event.rem_results.path))

    def test_failed_second_upload_keeps_the_original_results(self):
        """Když druhý soubor nic nezapíše, původní výsledky zůstanou."""
        self._post(f"{self.HEADER}\r\n{self.ROW}\r\n".encode())
        self.event.refresh_from_db()
        original_path = self.event.rem_results.path
        original_pk = Result.objects.get(event=self.event).pk

        empty_row = "\t".join(["Race", "Czech", "Rider", "Upload Club", "Příchozí", "10000000011", "3"])
        response = self._post(f"{self.HEADER}\r\n{empty_row}\r\n".encode())

        self.assertEqual(response.status_code, 200)
        self.event.refresh_from_db()
        self.assertEqual(Result.objects.get(event=self.event).pk, original_pk)
        self.assertEqual(self.event.rem_results.path, original_path)
        self.assertTrue(os.path.exists(original_path))

    def test_upload_without_results_does_not_lock_the_button(self):
        # Samá "Příchozí" kategorie — soubor je formálně v pořádku, ale nic nezapíše.
        row = "\t".join(["Race", "Czech", "Rider", "Upload Club", "Příchozí", "10000000011", "3"])
        response = self._post(f"{self.HEADER}\r\n{row}\r\n".encode())

        self.assertEqual(response.status_code, 200)
        self.event.refresh_from_db()
        self.assertFalse(self.event.rem_results)
        self.assertFalse(Result.objects.filter(event=self.event).exists())
        self.assertTrue(
            any("nezapsal žádný výsledek" in str(m) for m in response.context["messages"]),
            [str(m) for m in response.context["messages"]],
        )


class UciExportTests(TestCase):
    def setUp(self):
        self.staff_user = User.objects.create_user(
            first_name="UCI",
            last_name="Staff",
            username="uci_staff",
            email="uci_staff@example.com",
            password="StrongPass123!",
        )
        self.staff_user.is_active = True
        self.staff_user.is_staff = True
        self.staff_user.save()

        self.club = Club.objects.create(team_name="UCI Club")
        self.event = Event.objects.create(
            name="UCI Combined Race",
            date=date(2025, 6, 1),
            organizer=self.club,
            reg_open=False,
            type_for_ranking="Český pohár",
            is_uci_race=True,
            uci_event_code="D2EV268824",
            uci_code_women_elite="WE123",
            uci_code_men_elite="ME123",
            uci_code_women_under_23="WU23123",
            uci_code_men_under_23="MU23123",
            uci_code_women_junior="WJ123",
            uci_code_men_junior="MJ123",
        )

        self.men_u23 = Rider.objects.create(
            uci_id=10000000001,
            first_name="Adam",
            last_name="U23",
            gender="Muž",
            date_of_birth=date(2004, 1, 1),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            is_elite=True,
            plate=101,
        )
        self.men_elite_best = Rider.objects.create(
            uci_id=10000000002,
            first_name="Boris",
            last_name="Elite",
            gender="Muž",
            date_of_birth=date(1998, 1, 1),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            is_elite=True,
            plate=202,
        )
        self.men_elite_second = Rider.objects.create(
            uci_id=10000000003,
            first_name="Cyril",
            last_name="Elite",
            gender="Muž",
            date_of_birth=date(1995, 1, 1),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            is_elite=True,
            plate=303,
        )

        self.u23_result = Result.objects.create(
            event=self.event,
            rider=self.men_u23,
            date=self.event.date,
            event_type=self.event.type_for_ranking,
            organizer=self.club.team_name,
            category="Combined Men",
            place=1,
            points=100,
            is_20=True,
        )
        self.elite_best_result = Result.objects.create(
            event=self.event,
            rider=self.men_elite_best,
            date=self.event.date,
            event_type=self.event.type_for_ranking,
            organizer=self.club.team_name,
            category="Combined Men",
            place=4,
            points=70,
            is_20=True,
        )
        self.elite_second_result = Result.objects.create(
            event=self.event,
            rider=self.men_elite_second,
            date=self.event.date,
            event_type=self.event.type_for_ranking,
            organizer=self.club.team_name,
            category="Combined Men",
            place=5,
            points=60,
            is_20=True,
        )

        RaceRun.objects.create(
            result=self.u23_result,
            event=self.event,
            rider=self.men_u23,
            is_20=True,
            is_beginner=False,
            round_type="FINAL",
            finish_time=31.111,
        )
        RaceRun.objects.create(
            result=self.elite_best_result,
            event=self.event,
            rider=self.men_elite_best,
            is_20=True,
            is_beginner=False,
            round_type="FINAL",
            finish_time=33.333,
        )
        RaceRun.objects.create(
            result=self.elite_second_result,
            event=self.event,
            rider=self.men_elite_second,
            is_20=True,
            is_beginner=False,
            round_type="FINAL",
            finish_time=34.444,
        )

    def _create_uci_template(self):
        temp_dir = tempfile.mkdtemp()
        template_path = os.path.join(temp_dir, "uci-template.xlsx")
        workbook = Workbook()
        general_ws = workbook.active
        general_ws.title = "General"
        general_ws["A4"] = "Competition Code"
        general_ws["A5"] = "Event Code"
        results_ws = workbook.create_sheet("Results")
        headers = ["Rank", "BIB", "UCI ID", "Last Name", "First Name", "Country", "Team", "Gender", "Phase", "Heat", "Result", "IRM"]
        for index, header in enumerate(headers, start=1):
            results_ws.cell(1, index, header)
        workbook.create_sheet("Reference")
        workbook.create_sheet("Country Reference")
        workbook.save(template_path)
        return temp_dir, template_path

    def test_uci_export_creates_six_files_and_recalculates_rank_within_each_uci_group(self):
        self.client.force_login(self.staff_user)
        temp_dir, template_path = self._create_uci_template()

        try:
            with patch("event.views.views_admin.UCI_EXPORT_TEMPLATE", template_path):
                response = self.client.get(reverse("event:export_uci_results", kwargs={"event_id": self.event.id}))
        finally:
            for filename in os.listdir(temp_dir):
                os.remove(os.path.join(temp_dir, filename))
            os.rmdir(temp_dir)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")

        archive = zipfile.ZipFile(BytesIO(response.content))
        filenames = sorted(archive.namelist())
        self.assertEqual(len(filenames), 6)
        self.assertTrue(any("men_elite" in name for name in filenames))
        self.assertTrue(any("men_u23" in name for name in filenames))

        men_elite_name = next(name for name in filenames if "men_elite" in name)
        men_u23_name = next(name for name in filenames if "men_u23" in name)

        men_elite_workbook = load_workbook(BytesIO(archive.read(men_elite_name)))
        men_elite_results = men_elite_workbook["Results"]
        self.assertEqual(men_elite_results["A2"].value, 1)
        self.assertEqual(men_elite_results["C2"].value, self.men_elite_best.uci_id)
        self.assertEqual(men_elite_results["K2"].value, "1st, 33.333")
        self.assertEqual(men_elite_results["A3"].value, 2)
        self.assertEqual(men_elite_results["C3"].value, self.men_elite_second.uci_id)
        self.assertEqual(men_elite_results["K3"].value, "2nd, 34.444")

        men_u23_workbook = load_workbook(BytesIO(archive.read(men_u23_name)))
        men_u23_general = men_u23_workbook["General"]
        men_u23_results = men_u23_workbook["Results"]
        self.assertEqual(men_u23_general["B4"].value, "MU23123")
        self.assertEqual(men_u23_general["B5"].value, "D2EV268824")
        self.assertEqual(men_u23_results["A2"].value, 1)
        self.assertEqual(men_u23_results["C2"].value, self.men_u23.uci_id)

    def test_uci_export_redirects_with_flash_message_when_event_code_is_missing(self):
        self.client.force_login(self.staff_user)
        self.event.uci_event_code = ""
        self.event.save(update_fields=["uci_event_code"])
        temp_dir, template_path = self._create_uci_template()

        try:
            with patch("event.views.views_admin.UCI_EXPORT_TEMPLATE", template_path):
                response = self.client.get(
                    reverse("event:export_uci_results", kwargs={"event_id": self.event.id}),
                    follow=True,
                )
        finally:
            for filename in os.listdir(temp_dir):
                os.remove(os.path.join(temp_dir, filename))
            os.rmdir(temp_dir)

        self.assertRedirects(response, reverse("event:event-admin", kwargs={"pk": self.event.id}))
        messages = [message.message for message in get_messages(response.wsgi_request)]
        self.assertIn("U závodu chybí UCI_EVENT_CODE.", messages)

    def test_uci_export_service_builds_rows_and_zip_metadata(self):
        rows = build_uci_export_rows(self.event, "Men Elite")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["rank"], 1)
        self.assertEqual(rows[0]["uci_id"], self.men_elite_best.uci_id)
        self.assertEqual(rows[0]["result"], "1st, 33.333")

        temp_dir, template_path = self._create_uci_template()
        try:
            zip_name, zip_bytes, export_metadata = generate_uci_export_zip(self.event, template_path)
        finally:
            for filename in os.listdir(temp_dir):
                os.remove(os.path.join(temp_dir, filename))
            os.rmdir(temp_dir)

        self.assertTrue(zip_name.endswith(".zip"))
        self.assertEqual(len(export_metadata), 6)
        self.assertTrue(any(item["slug"] == "men_elite" and item["rows"] == 2 for item in export_metadata))

        archive = zipfile.ZipFile(BytesIO(zip_bytes))
        self.assertEqual(len(archive.namelist()), 6)


class EuropeanCupAdminTests(TestCase):
    def setUp(self):
        self.staff_user = User.objects.create_user(
            first_name="EC",
            last_name="Admin",
            username="ec_admin",
            email="ec_admin@example.com",
            password="StrongPass123!",
        )
        self.staff_user.is_staff = True
        self.staff_user.is_active = True
        self.staff_user.save(update_fields=["is_staff", "is_active"])

        self.club = Club.objects.create(team_name="European Club")
        self.event = Event.objects.create(
            name="UEC BMX Racing European Cup - Round 1",
            date=date.today() + timedelta(days=10),
            organizer=self.club,
            type_for_ranking="Evropský pohár",
            reg_open=False,
        )

    def _make_pdf_upload(self, filename="results.pdf", text="results"):
        buffer = BytesIO()
        pdf = canvas.Canvas(buffer)
        pdf.drawString(100, 750, text)
        pdf.showPage()
        pdf.save()
        return SimpleUploadedFile(filename, buffer.getvalue(), content_type="application/pdf")

    def test_ec_admin_get_does_not_generate_exports(self):
        self.client.force_login(self.staff_user)

        with patch("event.views.views_admin._generate_ec_file") as generate_ec_file_mock, patch(
            "event.views.views_admin.generate_insurance_file"
        ) as generate_insurance_file_mock:
            response = self.client.get(reverse("event:event-admin", kwargs={"pk": self.event.id}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "btn-generate-ec-file")
        self.assertContains(response, "btn-generate-ec-insurance-file")
        generate_ec_file_mock.assert_not_called()
        generate_insurance_file_mock.assert_not_called()

    def test_ec_admin_generate_ec_file_runs_only_on_explicit_post(self):
        self.client.force_login(self.staff_user)

        # _generate_ec_file musí vrátit reálnou cestu — view ji otevírá přes
        # open(path, "rb") do FileResponse. MagicMock by tu vytvořil FileIO nad
        # neplatným fd (closefd=True), který by při shutdownu zavřel cizí fd
        # (stdout) → "Bad file descriptor" a exit 120.
        with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
            tmp.write(b"dummy-ec-file")
            tmp_path = tmp.name
        self.addCleanup(lambda: os.path.exists(tmp_path) and os.unlink(tmp_path))

        with patch("event.views.views_admin._generate_ec_file", return_value=tmp_path) as generate_ec_file_mock:
            response = self.client.post(
                reverse("event:event-admin", kwargs={"pk": self.event.id}),
                {"btn-generate-ec-file": "1"},
            )

        self.assertEqual(response.status_code, 200)
        generate_ec_file_mock.assert_called_once_with(self.event)

    def test_ec_admin_rejects_non_pdf_results_upload(self):
        self.client.force_login(self.staff_user)

        response = self.client.post(
            reverse("event:event-admin", kwargs={"pk": self.event.id}),
            {
                "btn-upload-ec-results-pdf": "1",
                "results-pdf-files": SimpleUploadedFile(
                    "results.txt",
                    b"not-a-pdf",
                    content_type="text/plain",
                ),
            },
            follow=True,
        )

        self.assertRedirects(response, reverse("event:event-admin", kwargs={"pk": self.event.id}))
        messages = [message.message for message in get_messages(response.wsgi_request)]
        self.assertTrue(any("mus\u00ed b\u00fdt PDF soubor" in message for message in messages))

    def test_ec_admin_accepts_single_pdf_results_upload(self):
        self.client.force_login(self.staff_user)

        response = self.client.post(
            reverse("event:event-admin", kwargs={"pk": self.event.id}),
            {
                "btn-upload-ec-results-pdf": "1",
                "results-pdf-files": self._make_pdf_upload(),
            },
            follow=True,
        )

        self.assertRedirects(response, reverse("event:event-admin", kwargs={"pk": self.event.id}))
        self.event.refresh_from_db()
        self.assertTrue(bool(self.event.full_results))
        messages = [message.message for message in get_messages(response.wsgi_request)]
        self.assertIn("Výsledky byly nahrány a zveřejněny jako jedno sloučené PDF.", messages)

    def test_ec_admin_accepts_multiple_pdf_results_upload(self):
        self.client.force_login(self.staff_user)

        response = self.client.post(
            reverse("event:event-admin", kwargs={"pk": self.event.id}),
            {
                "btn-upload-ec-results-pdf": "1",
                "results-pdf-files": [
                    self._make_pdf_upload("results-1.pdf", "block-1"),
                    self._make_pdf_upload("results-2.pdf", "block-2"),
                    self._make_pdf_upload("results-3.pdf", "block-3"),
                ],
            },
            follow=True,
        )

        self.assertRedirects(response, reverse("event:event-admin", kwargs={"pk": self.event.id}))
        self.event.refresh_from_db()
        self.assertTrue(bool(self.event.full_results))
        messages = [message.message for message in get_messages(response.wsgi_request)]
        self.assertIn("Výsledky byly nahrány a zveřejněny jako jedno sloučené PDF.", messages)


class EventPropositionEditorUploadTests(TestCase):
    def setUp(self):
        self.temp_media_dir = tempfile.TemporaryDirectory()
        self.media_override = override_settings(MEDIA_ROOT=self.temp_media_dir.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)
        self.addCleanup(self.temp_media_dir.cleanup)

        self.club = Club.objects.create(team_name="Upload Club")

        self.club_manager = User.objects.create_user(
            first_name="Club",
            last_name="Manager",
            username="club_manager",
            email="club_manager@example.com",
            password="StrongPass123!",
        )
        self.club_manager.is_active = True
        self.club_manager.is_club_manager = True
        self.club_manager.club = self.club
        self.club_manager.save(update_fields=["is_active", "is_club_manager", "club"])

        self.regular_user = User.objects.create_user(
            first_name="Regular",
            last_name="User",
            username="regular_user",
            email="regular_user@example.com",
            password="StrongPass123!",
        )
        self.regular_user.is_active = True
        self.regular_user.save(update_fields=["is_active"])

    def _make_image_upload(self, name="editor-image.png", image_format="PNG"):
        buffer = BytesIO()
        image = Image.new("RGB", (32, 32), color=(12, 120, 220))
        image.save(buffer, format=image_format)
        return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/png")

    def test_club_manager_can_upload_editor_image(self):
        self.client.force_login(self.club_manager)

        response = self.client.post(
            reverse("event:proposition-editor-upload"),
            {"upload": self._make_image_upload()},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("url", response.json())
        self.assertIn("/media/proposition_uploads/", response.json()["url"])

    def test_regular_authenticated_user_cannot_upload_editor_image(self):
        self.client.force_login(self.regular_user)

        response = self.client.post(
            reverse("event:proposition-editor-upload"),
            {"upload": self._make_image_upload()},
        )

        self.assertEqual(response.status_code, 403)
        self.assertIn("error", response.json())

    def test_non_image_upload_is_rejected(self):
        self.client.force_login(self.club_manager)

        response = self.client.post(
            reverse("event:proposition-editor-upload"),
            {
                "upload": SimpleUploadedFile(
                    "editor-file.txt",
                    b"not-an-image",
                    content_type="text/plain",
                )
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.json())

    @override_settings(CKEDITOR_5_MAX_FILE_SIZE=0)
    def test_editor_upload_rejects_file_over_size_limit(self):
        self.client.force_login(self.club_manager)

        response = self.client.post(
            reverse("event:proposition-editor-upload"),
            {"upload": self._make_image_upload()},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("příliš velký", response.json()["error"]["message"])

    def test_editor_upload_rejects_disallowed_extension(self):
        self.client.force_login(self.club_manager)

        response = self.client.post(
            reverse("event:proposition-editor-upload"),
            {"upload": self._make_image_upload(name="editor-image.bmp")},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("není povolena", response.json()["error"]["message"])

    @override_settings(CKEDITOR_5_MAX_IMAGE_WIDTH=16, CKEDITOR_5_MAX_IMAGE_HEIGHT=16)
    def test_editor_upload_rejects_image_over_dimension_limit(self):
        self.client.force_login(self.club_manager)

        response = self.client.post(
            reverse("event:proposition-editor-upload"),
            {"upload": self._make_image_upload()},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("příliš rozměrný", response.json()["error"]["message"])


class EventPropositionSanitizationTests(TestCase):
    def setUp(self):
        self.club = Club.objects.create(team_name="Sanitize Club")
        self.user = Account.objects.create_user(
            first_name="Event",
            last_name="Editor",
            username="event_editor",
            email="event_editor@example.com",
            password="StrongPass123!",
        )
        self.event = Event.objects.create(
            name="Sanitized Proposition Event",
            date=date.today() + timedelta(days=20),
            organizer=self.club,
            type_for_ranking="Volný závod",
        )

    def test_event_proposition_save_sanitizes_html_and_preserves_safe_media(self):
        from event.models import EventProposition

        proposition = EventProposition.objects.create(
            event=self.event,
            created_by=self.user,
            updated_by=self.user,
            summary=(
                '<p>Summary</p><iframe src="https://www.youtube.com/embed/x"></iframe>'
                '<a href="https://www.youtube.com/watch?v=abc" target="_blank">Video</a>'
                '<img src="/media/proposition_uploads/test.png" onerror="alert(1)" alt="Track map">'
            ),
        )

        self.assertNotIn("<iframe", proposition.summary)
        self.assertIn('href="https://www.youtube.com/watch?v=abc"', proposition.summary)
        self.assertIn('rel="noopener noreferrer"', proposition.summary)
        self.assertIn('src="/media/proposition_uploads/test.png"', proposition.summary)
        self.assertNotIn("onerror", proposition.summary)


class EventPropositionFormTests(TestCase):
    def test_event_proposition_form_uses_ckeditor5_for_rich_text_fields(self):
        form = EventPropositionForm()

        for field_name in EventPropositionForm.RICH_TEXT_FIELDS:
            self.assertIsInstance(form.fields[field_name].widget, CKEditor5Widget)


class CommissarAssignmentsTests(TestCase):
    def setUp(self):
        self.commission_user = User.objects.create_user(
            first_name="Komise",
            last_name="User",
            username="commission_user",
            email="commission@example.com",
            password="StrongPass123!",
        )
        self.commission_user.is_active = True
        self.commission_user.is_commission = True
        self.commission_user.save(update_fields=["is_active", "is_commission"])

        self.staff_user = User.objects.create_user(
            first_name="Staff",
            last_name="Viewer",
            username="staff_viewer",
            email="staff_viewer@example.com",
            password="StrongPass123!",
        )
        self.staff_user.is_active = True
        self.staff_user.is_staff = True
        self.staff_user.save(update_fields=["is_active", "is_staff"])

        self.superuser = User.objects.create_user(
            first_name="Super",
            last_name="User",
            username="super_user",
            email="super_user@example.com",
            password="StrongPass123!",
        )
        self.superuser.is_active = True
        self.superuser.is_superuser = True
        self.superuser.save(update_fields=["is_active", "is_superuser"])

        self.club = Club.objects.create(team_name="Commissar Club")
        self.pcp = Commissar.objects.create(first_name="Petr", last_name="Hlavni", is_active=True)
        self.assist = Commissar.objects.create(first_name="Alena", last_name="Asistent", is_active=True)
        self.start = Commissar.objects.create(first_name="Start", last_name="Komisar", is_active=True)

        self.event = Event.objects.create(
            name="Commissar Race",
            date=date(date.today().year, 7, 15),
            organizer=self.club,
            type_for_ranking="Český pohár",
            reg_open=False,
        )

    def test_commission_user_sees_edit_button(self):
        self.client.force_login(self.commission_user)

        response = self.client.get(reverse("event:commissar-assignments"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Editovat")

    def test_staff_user_can_view_but_not_edit(self):
        self.client.force_login(self.staff_user)

        response = self.client.get(reverse("event:commissar-assignments"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Editovat")

    def test_superuser_sees_edit_button(self):
        self.client.force_login(self.superuser)

        response = self.client.get(reverse("event:commissar-assignments"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Editovat")

    def test_edit_mode_renders_sticky_change_bar(self):
        self.client.force_login(self.commission_user)

        response = self.client.get(
            f"{reverse('event:commissar-assignments')}?year={self.event.date.year}&edit=1"
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "commissar-edit-sticky-bar")
        self.assertContains(response, "Neuložené změny")

    def test_commission_user_can_update_assignments_and_audit_is_logged(self):
        self.client.force_login(self.commission_user)

        with self.assertLogs("audit", level="INFO") as audit_logs:
            response = self.client.post(
                reverse("event:commissar-assignments"),
                {
                    "year": str(self.event.date.year),
                    f"pcp_{self.event.id}": str(self.pcp.id),
                    f"pcp_assist_{self.event.id}": str(self.assist.id),
                    f"start_commissar_{self.event.id}": "",
                },
                follow=True,
            )

        self.assertRedirects(
            response,
            f"{reverse('event:commissar-assignments')}?year={self.event.date.year}",
            fetch_redirect_response=False,
        )
        self.event.refresh_from_db()
        self.assertEqual(self.event.pcp_id, self.pcp.id)
        self.assertEqual(self.event.pcp_assist_id, self.assist.id)
        self.assertTrue(any("commissar_assignment_updated" in line for line in audit_logs.output))

    def test_same_commissar_cannot_hold_two_roles_in_one_event(self):
        self.client.force_login(self.commission_user)

        response = self.client.post(
            reverse("event:commissar-assignments"),
            {
                "year": str(self.event.date.year),
                f"pcp_{self.event.id}": str(self.pcp.id),
                f"pcp_assist_{self.event.id}": str(self.pcp.id),
                f"start_commissar_{self.event.id}": "",
            },
            follow=True,
        )

        self.assertRedirects(
            response,
            f"{reverse('event:commissar-assignments')}?year={self.event.date.year}&edit=1",
            fetch_redirect_response=False,
        )
        self.event.refresh_from_db()
        self.assertIsNone(self.event.pcp_id)
        self.assertIsNone(self.event.pcp_assist_id)
        messages = [message.message for message in get_messages(response.wsgi_request)]
        self.assertTrue(any("nemůže být jeden rozhodčí nasazen do více rolí" in message for message in messages))

    def test_conflicting_concurrent_edit_is_rejected(self):
        self.client.force_login(self.commission_user)
        self.event.pcp = self.start
        self.event.save(update_fields=["pcp"])

        response = self.client.post(
            reverse("event:commissar-assignments"),
            {
                "year": str(self.event.date.year),
                f"original_pcp_{self.event.id}": "",
                f"original_pcp_assist_{self.event.id}": "",
                f"original_start_commissar_{self.event.id}": "",
                f"pcp_{self.event.id}": str(self.pcp.id),
                f"pcp_assist_{self.event.id}": "",
                f"start_commissar_{self.event.id}": "",
            },
            follow=True,
        )

        self.assertRedirects(
            response,
            f"{reverse('event:commissar-assignments')}?year={self.event.date.year}&edit=1",
            fetch_redirect_response=False,
        )
        self.event.refresh_from_db()
        self.assertEqual(self.event.pcp_id, self.start.id)
        messages = [message.message for message in get_messages(response.wsgi_request)]
        self.assertTrue(any("mezitím upravil někdo jiný" in message for message in messages))

    def test_event_model_rejects_duplicate_commissar_roles(self):
        self.event.pcp = self.pcp
        self.event.pcp_assist = self.pcp

        with self.assertRaises(ValidationError):
            self.event.full_clean()


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class RaceRunImportServiceTests(TestCase):
    def setUp(self):
        self.club = Club.objects.create(team_name="Import Club")
        self.event = Event.objects.create(
            name="Stats Import Race",
            date=date(2025, 10, 25),
            organizer=self.club,
            reg_open=False,
            type_for_ranking="Český pohár",
        )
        self.rider = Rider.objects.create(
            uci_id=10125224253,
            first_name="Simon",
            last_name="Aksamit",
            gender="Muž",
            date_of_birth=date(2009, 8, 2),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            class_20="Boys 15",
            class_24="Boys 15 and 16",
            plate_text="868",
        )
        self.result = Result.objects.create(
            event=self.event,
            date=self.event.date,
            event_type=self.event.type_for_ranking,
            organizer=self.club.team_name,
            rider=self.rider,
            first_name=self.rider.first_name,
            last_name=self.rider.last_name,
            club=self.club.team_name,
            category="Boys 15-16",
            place=7,
            points=75,
            is_beginner=False,
            is_20=True,
        )

    def test_import_event_runs_builds_race_runs_from_html_stats(self):
        target_dir = os.path.join(settings.MEDIA_ROOT, "event_stats", str(self.event.pk))
        if os.path.isdir(target_dir):
            for filename in os.listdir(target_dir):
                os.remove(os.path.join(target_dir, filename))
        os.makedirs(target_dir, exist_ok=True)

        motos_html = """<html><body>
        <table class="gridtable">
        <caption>Boys 15-16 (1 Riders)</caption>
        <tr><th>Plate</th><th>Club</th><th>Name</th><th>Moto 1</th><th>Moto 2</th></tr>
        <tr><td>868</td><td>Import Club</td><td>Simon Aksamit</td><td>40 / 1</td><td>83 / 7</td></tr>
        </table>
        </body></html>"""
        motos_results_html = """<html><body>
        <table class="gridtable">
        <caption>Boys 15-16 (1 Riders)</caption>
        <tr><th>Ranking</th><th>Plate</th><th>Club</th><th>Name</th><th>Moto-Points</th><th>Moto 1</th><th>Moto 2</th></tr>
        <tr><td>7</td><td>868</td><td>Import Club</td><td>Simon Aksamit</td><td>3</td><td>1st 1.921 / 12.441 / 29.224</td><td>2nd 1.955 / 12.700 / 29.753</td></tr>
        </table>
        </body></html>"""
        final_html = """<html><body>
        <table class="gridtable">
        <caption>Boys 15-16 (1 Riders)</caption>
        <tr><th>Final</th><th>Lane</th><th>Plate</th><th>Name</th><th>Club</th></tr>
        <tr><td>F1 (A)</td><td>Pick 3</td><td>868</td><td>Simon Aksamit</td><td>Import Club</td></tr>
        </table>
        </body></html>"""

        files = {
            "motos__sample.html": motos_html,
            "motos_results__sample.html": motos_results_html,
            "final__sample.html": final_html,
        }
        for filename, content in files.items():
            with open(os.path.join(target_dir, filename), "w", encoding="utf-8") as handle:
                handle.write(content)

        imported_runs = RaceRunImportService().import_event_runs(self.event)

        self.assertEqual(imported_runs["created"], 3)
        moto_1 = RaceRun.objects.get(result=self.result, round_type="MOTO", round_number=1)
        self.assertEqual(moto_1.heat_code, "40")
        self.assertEqual(moto_1.lane, 1)
        self.assertEqual(moto_1.place, "1st")
        self.assertEqual(moto_1.hill_time, 1.921)
        self.assertEqual(moto_1.split_1, 12.441)
        self.assertEqual(moto_1.finish_time, 29.224)
        self.assertEqual(moto_1.category, "Boys 15-16")
        self.assertEqual(moto_1.plate, "868")

        moto_2 = RaceRun.objects.get(result=self.result, round_type="MOTO", round_number=2)
        self.assertEqual(moto_2.heat_code, "83")
        self.assertEqual(moto_2.lane, 7)
        self.assertEqual(moto_2.place, "2nd")
        self.assertEqual(moto_2.finish_time, 29.753)

        final_run = RaceRun.objects.get(result=self.result, round_type="FINAL")
        self.assertEqual(final_run.heat_code, "F1 (A)")
        self.assertEqual(final_run.lane, 3)

    def test_import_event_runs_parses_rem_finish_and_hill_format(self):
        target_dir = os.path.join(settings.MEDIA_ROOT, "event_stats", str(self.event.pk))
        if os.path.isdir(target_dir):
            for filename in os.listdir(target_dir):
                os.remove(os.path.join(target_dir, filename))
        os.makedirs(target_dir, exist_ok=True)

        motos_html = """<html><body>
        <table class="gridtable">
        <caption>Boys 15-16 (1 Riders)</caption>
        <tr><th>Plate</th><th>Club</th><th>Name</th><th>Moto 1</th></tr>
        <tr><td>868</td><td>Import Club</td><td>Simon Aksamit</td><td>40 / 1</td></tr>
        </table>
        </body></html>"""
        motos_results_html = """<html><body>
        <table class="gridtable">
        <caption>Boys 15-16 (1 Riders)</caption>
        <tr><th>Ranking</th><th>Plate</th><th>Club</th><th>Name</th><th>Moto-Points</th><th>Moto 1</th></tr>
        <tr><td>7</td><td>868</td><td>Import Club</td><td>Simon Aksamit</td><td>3</td><td>3rd<br><small>39,205<br>{1.753}</small></td></tr>
        </table>
        </body></html>"""

        files = {
            "motos__sample.html": motos_html,
            "motos_results__sample.html": motos_results_html,
        }
        for filename, content in files.items():
            with open(os.path.join(target_dir, filename), "w", encoding="utf-8") as handle:
                handle.write(content)

        imported_runs = RaceRunImportService().import_event_runs(self.event)

        self.assertEqual(imported_runs["created"], 1)
        moto_1 = RaceRun.objects.get(result=self.result, round_type="MOTO", round_number=1)
        self.assertEqual(moto_1.place, "3rd")
        self.assertEqual(moto_1.hill_time, 1.753)
        self.assertIsNone(moto_1.split_1)
        self.assertEqual(moto_1.finish_time, 39.205)

    def test_import_event_runs_parses_final_result_list_times_and_places(self):
        target_dir = os.path.join(settings.MEDIA_ROOT, "event_stats", str(self.event.pk))
        if os.path.isdir(target_dir):
            for filename in os.listdir(target_dir):
                os.remove(os.path.join(target_dir, filename))
        os.makedirs(target_dir, exist_ok=True)

        final_start_html = """<html><body>
        <table class="gridtable">
        <caption>Boys 15-16 (1 Riders)</caption>
        <tr><th>Final</th><th>Lane</th><th>Plate</th><th>Name</th><th>Club</th></tr>
        <tr><td>F1 (A)</td><td>Pick 3</td><td>868</td><td>Simon Aksamit</td><td>Import Club</td></tr>
        </table>
        </body></html>"""
        final_result_html = """<html><body>
        <table class="gridtable">
        <caption>Boys 15-16 (1 Riders)</caption>
        <tr><th>Final</th><th>Result</th><th>Plate</th><th>Club</th><th>Name</th></tr>
        <tr><td>F1 (A)</td><td>1st<br><small>33,380</small></td><td>868</td><td>Import Club</td><td>Simon Aksamit</td></tr>
        </table>
        </body></html>"""

        for filename, content in {
            "final__sample.html": final_start_html,
            "final_results__sample.html": final_result_html,
        }.items():
            with open(os.path.join(target_dir, filename), "w", encoding="utf-8") as handle:
                handle.write(content)

        imported_runs = RaceRunImportService().import_event_runs(self.event)

        self.assertEqual(imported_runs["created"], 1)
        final_run = RaceRun.objects.get(result=self.result, round_type="FINAL")
        self.assertEqual(final_run.heat_code, "F1 (A)")
        self.assertEqual(final_run.lane, 3)
        self.assertEqual(final_run.place, "1st")
        self.assertEqual(final_run.finish_time, 33.380)

    def test_import_event_runs_creates_runs_without_result(self):
        self.result.delete()
        target_dir = os.path.join(settings.MEDIA_ROOT, "event_stats", str(self.event.pk))
        if os.path.isdir(target_dir):
            for filename in os.listdir(target_dir):
                os.remove(os.path.join(target_dir, filename))
        os.makedirs(target_dir, exist_ok=True)

        motos_html = """<html><body>
        <table class="gridtable">
        <caption>Boys 15-16 (1 Riders)</caption>
        <tr><th>Plate</th><th>Club</th><th>Name</th><th>Moto 1</th></tr>
        <tr><td>868</td><td>Import Club</td><td>Simon Aksamit</td><td>40 / 1</td></tr>
        </table>
        </body></html>"""
        motos_results_html = """<html><body>
        <table class="gridtable">
        <caption>Boys 15-16 (1 Riders)</caption>
        <tr><th>Ranking</th><th>Plate</th><th>Club</th><th>Name</th><th>Moto-Points</th><th>Moto 1</th></tr>
        <tr><td>7</td><td>868</td><td>Import Club</td><td>Simon Aksamit</td><td>3</td><td>3rd<br><small>39,205<br>{1.753}</small></td></tr>
        </table>
        </body></html>"""

        for filename, content in {
            "motos__sample.html": motos_html,
            "motos_results__sample.html": motos_results_html,
        }.items():
            with open(os.path.join(target_dir, filename), "w", encoding="utf-8") as handle:
                handle.write(content)

        imported_runs = RaceRunImportService().import_event_runs(self.event)

        self.assertEqual(imported_runs["created"], 1)
        moto_1 = RaceRun.objects.get(event=self.event, rider=self.rider, round_type="MOTO", round_number=1)
        self.assertIsNone(moto_1.result)
        self.assertFalse(moto_1.is_beginner)
        self.assertTrue(moto_1.is_20)
        self.assertEqual(moto_1.finish_time, 39.205)


class EventFileReplacementSignalTests(TestCase):
    def setUp(self):
        self.temp_media_dir = tempfile.TemporaryDirectory()
        self.media_override = override_settings(MEDIA_ROOT=self.temp_media_dir.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)
        self.addCleanup(self.temp_media_dir.cleanup)

        self.club = Club.objects.create(team_name="Signal Club")
        self.event = Event.objects.create(
            name="Signal Race",
            date=date.today(),
            organizer=self.club,
            type_for_ranking="Volný závod",
            proposition=SimpleUploadedFile("old-proposition.pdf", b"old-file", content_type="application/pdf"),
        )

    def test_replaced_file_is_deleted_only_after_commit(self):
        old_file_name = self.event.proposition.name
        old_file_path = self.event.proposition.path

        with self.captureOnCommitCallbacks(execute=True):
            self.event.proposition = SimpleUploadedFile(
                "new-proposition.pdf",
                b"new-file",
                content_type="application/pdf",
            )
            self.event.save(update_fields=["proposition"])

        self.event.refresh_from_db()
        self.assertNotEqual(self.event.proposition.name, old_file_name)
        self.assertFalse(os.path.exists(old_file_path))

    def test_replaced_file_survives_transaction_rollback(self):
        old_file_name = self.event.proposition.name
        old_file_path = self.event.proposition.path

        with self.assertRaisesMessage(RuntimeError, "rollback"):
            with transaction.atomic():
                self.event.proposition = SimpleUploadedFile(
                    "rolled-back-proposition.pdf",
                    b"new-file",
                    content_type="application/pdf",
                )
                self.event.save(update_fields=["proposition"])
                raise RuntimeError("rollback")

        self.event.refresh_from_db()
        self.assertEqual(self.event.proposition.name, old_file_name)
        self.assertTrue(os.path.exists(old_file_path))


class RecalculateAllBalancesTests(TestCase):
    def setUp(self):
        self.active_user = User.objects.create_user(
            first_name="Active",
            last_name="User",
            username="active_user",
            email="active@example.com",
            password="StrongPass123!",
        )
        self.active_user.is_active = True
        self.active_user.credit = 999
        self.active_user.save(update_fields=["is_active", "credit"])

        self.inactive_user = User.objects.create_user(
            first_name="Inactive",
            last_name="User",
            username="inactive_user",
            email="inactive@example.com",
            password="StrongPass123!",
        )
        self.inactive_user.is_active = False
        self.inactive_user.save(update_fields=["is_active"])

        CreditTransaction.objects.create(user=self.active_user, amount=300, payment_complete=True)
        DebetTransaction.objects.create(user=self.active_user, amount=120, payment_valid=True)
        CreditTransaction.objects.create(user=self.inactive_user, amount=500, payment_complete=True)

        User.objects.filter(pk=self.active_user.pk).update(credit=999)
        User.objects.filter(pk=self.inactive_user.pk).update(credit=777)

    def test_recalculate_all_balances_updates_only_active_users(self):
        recalculate_all_balances()

        self.active_user.refresh_from_db()
        self.inactive_user.refresh_from_db()

        self.assertEqual(self.active_user.credit, 180)
        self.assertEqual(self.inactive_user.credit, 777)


class RaceRunImportEncodingTests(TestCase):
    """Tests for encoding fallback and counts_by_round in import service."""

    def setUp(self):
        self.temp_media_dir = tempfile.TemporaryDirectory()
        self.media_override = override_settings(MEDIA_ROOT=self.temp_media_dir.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)
        self.addCleanup(self.temp_media_dir.cleanup)

        self.club = Club.objects.create(team_name="Encoding Club")
        self.event = Event.objects.create(
            name="Encoding Race",
            date=date(2025, 6, 1),
            organizer=self.club,
            reg_open=False,
            type_for_ranking="Český pohár",
        )
        self.rider = Rider.objects.create(
            uci_id=10199900001,
            first_name="Tomáš",
            last_name="Dvořák",
            gender="Muž",
            date_of_birth=date(2005, 3, 15),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            class_20="Boys 19",
            plate_text="99",
        )

    def _write_file(self, path, content, encoding="utf-8"):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding=encoding) as f:
            f.write(content)

    def _motos_html(self, name="Tomáš Dvořák"):
        return f"""<html><body>
        <table><caption>Boys 19 (1 Riders)</caption>
        <tr><th>Plate</th><th>Club</th><th>Name</th><th>Moto 1</th></tr>
        <tr><td>99</td><td>Encoding Club</td><td>{name}</td><td>10 / 1</td></tr>
        </table></body></html>"""

    def test_extract_tables_reads_cp1250_file(self):
        with tempfile.NamedTemporaryFile(suffix=".html", delete=False) as f:
            tmp_path = f.name
        try:
            with open(tmp_path, "w", encoding="cp1250") as f:
                f.write(self._motos_html("Tomáš Dvořák"))
            tables = _extract_tables(tmp_path)
            self.assertEqual(len(tables), 1)
            self.assertEqual(tables[0]["category"], "Boys 19")
            self.assertIn("Tomáš Dvořák", tables[0]["rows"][0][2]["text"])
        finally:
            os.unlink(tmp_path)

    def test_extract_tables_returns_empty_on_unreadable_file(self):
        with tempfile.NamedTemporaryFile(suffix=".html", delete=False) as f:
            f.write(b"\xff\xfe" + "Garbage".encode("utf-32"))
            tmp_path = f.name
        try:
            tables = _extract_tables(tmp_path)
            self.assertEqual(tables, [])
        finally:
            os.unlink(tmp_path)

    def test_import_returns_counts_by_round(self):
        Result.objects.create(
            event=self.event, date=self.event.date,
            event_type=self.event.type_for_ranking,
            organizer=self.club.team_name, rider=self.rider,
            first_name=self.rider.first_name, last_name=self.rider.last_name,
            club=self.club.team_name, category="Boys 19",
            place=1, points=100, is_beginner=False, is_20=True,
        )
        stats_dir = os.path.join(settings.MEDIA_ROOT, "event_stats", str(self.event.pk))
        os.makedirs(stats_dir, exist_ok=True)
        final_html = """<html><body>
        <table><caption>Boys 19 (1 Riders)</caption>
        <tr><th>Final</th><th>Lane</th><th>Plate</th><th>Name</th><th>Club</th></tr>
        <tr><td>F1 (A)</td><td>1</td><td>99</td><td>Tomáš Dvořák</td><td>Encoding Club</td></tr>
        </table></body></html>"""
        self._write_file(os.path.join(stats_dir, "final__r.html"), final_html)
        self._write_file(os.path.join(stats_dir, "motos__r.html"), self._motos_html())

        result = RaceRunImportService().import_event_runs(self.event)

        self.assertIn("counts_by_round", result)
        self.assertEqual(result["counts_by_round"].get("FINAL", 0), 1)
        self.assertEqual(result["counts_by_round"].get("MOTO", 0), 1)
        self.assertEqual(result["created"], 2)

    def test_import_deduplicates_unmatched(self):
        stats_dir = os.path.join(settings.MEDIA_ROOT, "event_stats", str(self.event.pk))
        os.makedirs(stats_dir, exist_ok=True)
        unknown_html = """<html><body>
        <table><caption>Boys 19 (1 Riders)</caption>
        <tr><th>Plate</th><th>Club</th><th>Name</th><th>Moto 1</th></tr>
        <tr><td>999</td><td>X</td><td>Nobody Known</td><td>10 / 1</td></tr>
        </table></body></html>"""
        unknown_results_html = """<html><body>
        <table><caption>Boys 19 (1 Riders)</caption>
        <tr><th>Ranking</th><th>Plate</th><th>Club</th><th>Name</th><th>Moto-Points</th><th>Moto 1</th></tr>
        <tr><td>1</td><td>999</td><td>X</td><td>Nobody Known</td><td>1</td><td>1st 30.0</td></tr>
        </table></body></html>"""
        self._write_file(os.path.join(stats_dir, "motos__r.html"), unknown_html)
        self._write_file(os.path.join(stats_dir, "motos_results__r.html"), unknown_results_html)

        result = RaceRunImportService().import_event_runs(self.event)

        unmatched = result["unmatched"]
        keys = [(u["category"], u["plate"], u["name"]) for u in unmatched]
        self.assertEqual(len(keys), len(set(keys)), "unmatched contains duplicates")
        self.assertEqual(len(unmatched), 1)


class RemTsvRaceRunImportTests(TestCase):
    def setUp(self):
        self.temp_media_dir = tempfile.TemporaryDirectory()
        self.media_override = override_settings(MEDIA_ROOT=self.temp_media_dir.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)
        self.addCleanup(self.temp_media_dir.cleanup)

        self.club = Club.objects.create(team_name="TSV Club")
        self.event = Event.objects.create(
            name="TSV Race",
            date=date(2026, 8, 30),
            organizer=self.club,
            reg_open=False,
            type_for_ranking="Mistrovství ČR družstev",
        )
        self.rider = Rider.objects.create(
            uci_id=10125224253,
            first_name="Šimon",
            last_name="Aksamit",
            gender="Muž",
            date_of_birth=date(2009, 8, 2),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            class_20="Men Junior",
            plate_text="868",
        )

    def _tsv(self):
        headers = [
            "EVENT_NAME", "FIRST_NAME", "LAST_NAME", "CLUB", "CLASS", "TEAM",
            "SEX", "BIRTHDATE", "UCIID", "PLATE", "TRANSPONDER",
            "CLASS_RANKING",
            "MOTO1_GATE", "MOTO1_LANE", "MOTO1_PLACE", "MOTO1_RACE_POINTS", "MOTO1_MOTO_POINTS", "MOTO1_TIME",
            "MOTO2_GATE", "MOTO2_LANE", "MOTO2_PLACE", "MOTO2_RACE_POINTS", "MOTO2_MOTO_POINTS", "MOTO2_TIME",
            "F4_GATE", "F4_LANE", "F4_PLACE", "F4_RACE_POINTS", "F4_MOTO_POINTS", "F4_TIME",
            "FINAL_GATE", "FINAL_LANE", "FINAL_PLACE", "FINAL_RACE_POINTS", "FINAL_MOTO_POINTS", "FINAL_TIME",
        ]
        values = [
            self.event.name, "Šimon", "Aksamit", self.club.team_name, "Men Under 23", "Alpha",
            "M", "02-08-2009", "10125224253", "868", "FP-09060",
            "9",
            "48", "6", "3rd", "6", "3", "33.941",
            "97", "2", "5th", "4", "5", "32.743",
            "16", "4", "2nd", "7", "2", "31.111",
            "", "", "", "", "", "",
        ]
        return "\t".join(headers) + "\n" + "\t".join(values) + "\n"

    def test_import_file_builds_race_runs_from_rem_tsv_snapshot(self):
        path = os.path.join(settings.MEDIA_ROOT, "event_stats", str(self.event.pk), "overall_results__race.txt")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(self._tsv())

        result = RemTsvRaceRunImportService().import_file(self.event, path)

        self.assertEqual(result["created"], 3)
        self.assertEqual(result["counts_by_round"], {"MOTO": 2, "F4": 1})
        moto_1 = RaceRun.objects.get(event=self.event, rider=self.rider, round_type="MOTO", round_number=1)
        self.assertEqual(moto_1.category, "Men Under 23")
        self.assertEqual(moto_1.plate, "868")
        self.assertEqual(moto_1.gate, 48)
        self.assertEqual(moto_1.lane, 6)
        self.assertEqual(moto_1.place, "3rd")
        self.assertEqual(moto_1.race_points, 6)
        self.assertEqual(moto_1.moto_points, 3)
        self.assertEqual(moto_1.finish_time, 33.941)
        self.assertTrue(moto_1.qualified_to_next_round)
        f4 = RaceRun.objects.get(event=self.event, rider=self.rider, round_type="F4")
        self.assertEqual(f4.place, "2nd")
        self.assertEqual(f4.race_points, 5)
        self.assertFalse(f4.qualified_to_next_round)


class McrClubUnfinishedRunPointsTests(TestCase):
    """Bodování jízd, které jezdec nedojel — DNF, DNS a REL."""

    HEADERS = [
        "EVENT_NAME", "FIRST_NAME", "LAST_NAME", "CLUB", "CLASS", "UCIID", "PLATE",
        "MOTO1_GATE", "MOTO1_LANE", "MOTO1_PLACE", "MOTO1_RACE_POINTS", "MOTO1_MOTO_POINTS", "MOTO1_TIME",
    ]

    def setUp(self):
        self.temp_media_dir = tempfile.TemporaryDirectory()
        self.media_override = override_settings(MEDIA_ROOT=self.temp_media_dir.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)
        self.addCleanup(self.temp_media_dir.cleanup)

        self.club = Club.objects.create(team_name="DNF Club")
        self.event = Event.objects.create(
            name="DNF Race",
            date=date(2026, 8, 30),
            organizer=self.club,
            reg_open=False,
            type_for_ranking="Mistrovství ČR družstev",
        )
        # Pět jezdců na jedné brance; jeden z nich nenastoupí.
        self.places = ["1st", "2nd", "DNF", "REL+2", "DNS"]
        self.riders = [
            Rider.objects.create(
                uci_id=10000000020 + index,
                first_name=f"Rider{index}",
                last_name="Heat",
                gender="Muž",
                date_of_birth=date(2010, 1, 1),
                club=self.club,
                is_active=True,
                is_approved=True,
                valid_licence=True,
                class_20="Boys 15",
                plate_text=str(100 + index),
            )
            for index in range(len(self.places))
        ]

    def _tsv(self):
        rows = []
        for index, (rider, place) in enumerate(zip(self.riders, self.places)):
            rows.append("\t".join([
                self.event.name, rider.first_name, rider.last_name, self.club.team_name,
                "Boys 15", str(rider.uci_id), rider.plate_text,
                "48", str(index + 1), place, "", "", "",
            ]))
        return "\t".join(self.HEADERS) + "\n" + "\n".join(rows) + "\n"

    def _import(self):
        path = os.path.join(settings.MEDIA_ROOT, "event_stats", str(self.event.pk), "overall_results__race.txt")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(self._tsv())
        RemTsvRaceRunImportService().import_file(self.event, path)
        return {
            run.rider_id: run
            for run in RaceRun.objects.filter(event=self.event, round_type="MOTO")
        }

    def test_dnf_scores_the_last_place_in_its_heat(self):
        runs = self._import()
        # Na brance stálo pět jezdců, jeden nenastoupil — jelo se ve čtyřech,
        # takže poslední místo je čtvrté a za něj je pět bodů.
        self.assertEqual(runs[self.riders[2].id].race_points, 5)

    def test_dns_and_rel_score_nothing(self):
        runs = self._import()
        self.assertEqual(runs[self.riders[3].id].race_points, 0)
        self.assertEqual(runs[self.riders[4].id].race_points, 0)

    def test_finished_places_keep_their_points(self):
        runs = self._import()
        self.assertEqual(runs[self.riders[0].id].race_points, 8)
        self.assertEqual(runs[self.riders[1].id].race_points, 7)


class ImportStatsViewTests(TestCase):
    """Tests for the import_event_stats view (upload, delete, phase warnings)."""

    def setUp(self):
        self.temp_media_dir = tempfile.TemporaryDirectory()
        self.media_override = override_settings(MEDIA_ROOT=self.temp_media_dir.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)
        self.addCleanup(self.temp_media_dir.cleanup)

        self.staff_user = User.objects.create_user(
            first_name="Stats", last_name="Admin",
            username="stats_admin", email="stats_admin@example.com", password="Pass123!",
        )
        self.staff_user.is_staff = True
        self.staff_user.is_active = True
        self.staff_user.save()
        self.club = Club.objects.create(team_name="Stats Club")
        self.event = Event.objects.create(
            name="Stats Race", date=date(2025, 9, 1),
            organizer=self.club, reg_open=False,
            type_for_ranking="Český pohár",
        )
        self.url = reverse("event:import-stats", kwargs={"pk": self.event.pk})
        self.client.force_login(self.staff_user)

    def _html_file(self, name="test.html", size=100):
        content = b"<html><body><table></table></body></html>" + b"x" * size
        return SimpleUploadedFile(name, content, content_type="text/html")

    def test_upload_rejects_file_over_size_limit(self):
        big_content = b"x" * (2 * 1024 * 1024 + 1)
        big_file = SimpleUploadedFile("big.html", big_content, content_type="text/html")
        response = self.client.post(self.url, {"motos": big_file}, follow=True)

        msgs = [m.message for m in get_messages(response.wsgi_request)]
        self.assertTrue(any("příliš velký" in m for m in msgs))
        stats_dir = os.path.join(settings.MEDIA_ROOT, "event_stats", str(self.event.pk))
        saved = os.listdir(stats_dir) if os.path.isdir(stats_dir) else []
        self.assertEqual(saved, [])

    def test_get_shows_phase_warning_on_mismatch(self):
        stats_dir = os.path.join(settings.MEDIA_ROOT, "event_stats", str(self.event.pk))
        os.makedirs(stats_dir, exist_ok=True)
        with open(os.path.join(stats_dir, "motos__start.html"), "w") as f:
            f.write("<html></html>")

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        phase_warnings = response.context["phase_warnings"]
        self.assertTrue(any("Motos" in w for w in phase_warnings))

    def test_delete_key_rejects_unknown_key(self):
        response = self.client.post(self.url, {"delete_key": "../etc/passwd"}, follow=True)

        msgs = [m.message for m in get_messages(response.wsgi_request)]
        self.assertTrue(any("Neplatný klíč" in m for m in msgs))

    def test_upload_success_message_lists_section_names(self):
        response = self.client.post(
            self.url, {"motos": self._html_file("motos.html")}, follow=True
        )
        msgs = [m.message for m in get_messages(response.wsgi_request)]
        self.assertTrue(any("Motos" in m for m in msgs))

    def test_upload_accepts_htm_extension(self):
        htm_file = SimpleUploadedFile("start.htm", b"<html><body></body></html>", content_type="text/html")
        response = self.client.post(self.url, {"motos": htm_file}, follow=True)

        msgs = [m.message for m in get_messages(response.wsgi_request)]
        self.assertTrue(any("Motos" in m for m in msgs), f"No success message, got: {msgs}")

    def test_upload_rejects_non_html_file_with_warning(self):
        pdf_file = SimpleUploadedFile("results.pdf", b"%PDF-1.4 content", content_type="application/pdf")
        response = self.client.post(self.url, {"motos": pdf_file}, follow=True)

        msgs = [m.message for m in get_messages(response.wsgi_request)]
        self.assertTrue(any("html" in m.lower() or "nahrán" in m.lower() for m in msgs))

    def test_upload_overall_results_txt_file_accepted(self):
        txt_file = SimpleUploadedFile("results.txt", b"uci_id\tname\ttime\n12345\tNovak\t30.0", content_type="text/plain")
        response = self.client.post(self.url, {"overall_results": txt_file}, follow=True)

        msgs = [m.message for m in get_messages(response.wsgi_request)]
        self.assertFalse(
            any("html" in m.lower() and "povoleny" in m.lower() for m in msgs),
            f"TXT should be accepted for overall_results, got: {msgs}",
        )

    def test_empty_form_post_redirects_without_error(self):
        response = self.client.post(self.url, {}, follow=True)

        self.assertEqual(response.status_code, 200)

    def test_upload_multiple_sections_counts_correctly(self):
        response = self.client.post(
            self.url,
            {
                "motos": self._html_file("motos.html"),
                "final": self._html_file("final.html"),
            },
            follow=True,
        )
        msgs = [m.message for m in get_messages(response.wsgi_request)]
        success_msgs = [m for m in msgs if "Nahráno" in m or "Motos" in m or "Finále" in m]
        self.assertTrue(len(success_msgs) > 0)

    def test_upload_saves_file_to_media_dir(self):
        response = self.client.post(
            self.url, {"final": self._html_file("final.html")}, follow=True
        )

        self.assertEqual(response.status_code, 200)
        stats_dir = os.path.join(settings.MEDIA_ROOT, "event_stats", str(self.event.pk))
        saved = os.listdir(stats_dir) if os.path.isdir(stats_dir) else []
        self.assertTrue(any("final__" in f for f in saved))

    def test_delete_all_removes_all_files(self):
        self.client.post(self.url, {"motos": self._html_file("motos.html")}, follow=True)
        self.client.post(self.url, {"final": self._html_file("final.html")}, follow=True)
        stats_dir = os.path.join(settings.MEDIA_ROOT, "event_stats", str(self.event.pk))
        self.assertTrue(len(os.listdir(stats_dir)) > 0)

        response = self.client.post(self.url, {"delete_all": "true"}, follow=True)

        msgs = [m.message for m in get_messages(response.wsgi_request)]
        self.assertTrue(any("smazán" in m.lower() for m in msgs))
        remaining = os.listdir(stats_dir) if os.path.isdir(stats_dir) else []
        self.assertEqual(remaining, [])

    def test_delete_key_removes_specific_file(self):
        self.client.post(self.url, {"motos": self._html_file("motos.html")}, follow=True)
        self.client.post(self.url, {"final": self._html_file("final.html")}, follow=True)

        response = self.client.post(self.url, {"delete_key": "motos"}, follow=True)

        self.assertEqual(response.status_code, 200)
        stats_dir = os.path.join(settings.MEDIA_ROOT, "event_stats", str(self.event.pk))
        remaining = os.listdir(stats_dir)
        self.assertFalse(any("motos__" in f for f in remaining))
        self.assertTrue(any("final__" in f for f in remaining))

    def test_requires_staff_login(self):
        self.client.logout()
        response = self.client.get(self.url)
        self.assertNotEqual(response.status_code, 200)

    def test_get_shows_upload_form(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("upload_sections", response.context)
        self.assertIn("overall_results_field", response.context)


class EventStructuredDataTests(TestCase):
    def setUp(self):
        cache.clear()
        self.club = Club.objects.create(
            team_name="BMX Klub Praha",
            street="Dráhová 1",
            city="Praha",
            zip_code="10000",
            web="https://praha.example.com/",
        )
        self.event = Event.objects.create(
            name="Velká cena Prahy",
            date=date(2026, 6, 20),
            organizer=self.club,
            type_for_ranking="Český pohár",
        )
        EventProposition.objects.create(
            event=self.event,
            venue_name="BMX dráha Praha",
            venue_address="Dráhová 1, Praha",
            summary="<p>Závod Českého poháru v BMX Racing.</p>",
            is_published=True,
        )

    def _json_ld_graph(self, response):
        html = response.content.decode()
        start_marker = '<script type="application/ld+json">'
        start = html.index(start_marker) + len(start_marker)
        end = html.index("</script>", start)
        data = json.loads(html[start:end].strip())
        return data.get("@graph", [data])

    def _sports_events(self, response):
        events = []
        for item in self._json_ld_graph(response):
            if item.get("@type") == "SportsEvent":
                events.append(item)
            if item.get("@type") == "ItemList":
                for element in item.get("itemListElement", []):
                    event = element.get("item")
                    if event and event.get("@type") == "SportsEvent":
                        events.append(event)
        return events

    def _sports_event_by_name(self, response, name):
        return next(
            event for event in self._sports_events(response)
            if event.get("name") == name
        )

    def assertRichSportsEvent(self, event_data):
        self.assertEqual(event_data["location"]["@type"], "Place")
        self.assertEqual(event_data["location"]["name"], "BMX dráha Praha")
        self.assertEqual(event_data["location"]["address"]["addressCountry"], "CZ")
        self.assertEqual(event_data["endDate"], "2026-06-20")
        self.assertTrue(event_data["image"][0].endswith("/static/images/homepage/bmx.png"))
        self.assertIn("Závod Českého poháru", event_data["description"])
        self.assertIn("performer", event_data)
        self.assertEqual(event_data["organizer"]["url"], "https://praha.example.com/")
        self.assertEqual(event_data["offers"]["@type"], "Offer")

    def test_event_detail_outputs_valid_sports_event_schema_fields(self):
        response = self.client.get(reverse("event:event-detail", kwargs={"pk": self.event.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertRichSportsEvent(self._sports_events(response)[0])

    def test_event_list_outputs_valid_sports_event_schema_fields(self):
        response = self.client.get(reverse("event:events"))

        self.assertEqual(response.status_code, 200)
        self.assertRichSportsEvent(
            self._sports_event_by_name(response, self.event.name)
        )

    def test_results_outputs_valid_sports_event_schema_fields(self):
        response = self.client.get(reverse("event:results", kwargs={"pk": self.event.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertRichSportsEvent(self._sports_events(response)[0])

    def test_offers_default_to_zero_price_without_classes_and_fees(self):
        response = self.client.get(reverse("event:event-detail", kwargs={"pk": self.event.pk}))

        offers = self._sports_events(response)[0]["offers"]
        self.assertEqual(offers["priceCurrency"], "CZK")
        self.assertEqual(offers["price"], 0)
        self.assertNotIn("validFrom", offers)

    def test_offers_price_is_lowest_positive_fee(self):
        classes = EntryClasses.objects.create(
            event_name="Velká cena Prahy",
            boys_8_fee=300,
            girls_8_fee=250,
            men_elite_fee=400,
        )
        self.event.classes_and_fees_like = classes
        self.event.save()

        response = self.client.get(reverse("event:event-detail", kwargs={"pk": self.event.pk}))

        offers = self._sports_events(response)[0]["offers"]
        self.assertEqual(offers["price"], 250)

    def test_offers_include_valid_from_when_registration_opens(self):
        self.event.reg_open_from = timezone.make_aware(timezone.datetime(2026, 5, 1, 8, 0))
        self.event.save()
        self.event.refresh_from_db()

        response = self.client.get(reverse("event:event-detail", kwargs={"pk": self.event.pk}))

        offers = self._sports_events(response)[0]["offers"]
        self.assertEqual(offers["validFrom"], self.event.reg_open_from.isoformat())

    def test_offers_in_event_list_use_lowest_positive_fee(self):
        classes = EntryClasses.objects.create(
            event_name="Velká cena Prahy",
            boys_8_fee=300,
            girls_8_fee=250,
        )
        self.event.classes_and_fees_like = classes
        self.event.save()

        response = self.client.get(reverse("event:events"))

        offers = self._sports_event_by_name(response, self.event.name)["offers"]
        self.assertEqual(offers["price"], 250)
        self.assertEqual(offers["priceCurrency"], "CZK")

    def _make_event_photo(self, event, name="event-photo.png", order=0, color=(200, 50, 50)):
        buffer = BytesIO()
        Image.new("RGB", (16, 16), color=color).save(buffer, format="PNG")
        upload = SimpleUploadedFile(name, buffer.getvalue(), content_type="image/png")
        return EventPhoto.objects.create(event=event, photo=upload, order=order)

    def test_image_uses_event_photo_when_available(self):
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                photo = self._make_event_photo(self.event)

                response = self.client.get(reverse("event:event-detail", kwargs={"pk": self.event.pk}))

                images = self._sports_events(response)[0]["image"]
                self.assertEqual(len(images), 1)
                self.assertTrue(images[0].endswith(photo.photo.url))
                self.assertTrue(images[0].startswith("http"))

    def test_image_includes_all_event_photos_in_order(self):
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                first = self._make_event_photo(self.event, name="first.png", order=0)
                second = self._make_event_photo(self.event, name="second.png", order=1)

                response = self.client.get(reverse("event:event-detail", kwargs={"pk": self.event.pk}))

                images = self._sports_events(response)[0]["image"]
                self.assertEqual(len(images), 2)
                self.assertTrue(images[0].endswith(first.photo.url))
                self.assertTrue(images[1].endswith(second.photo.url))

    def test_image_in_event_list_uses_event_photo(self):
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                photo = self._make_event_photo(self.event)

                response = self.client.get(reverse("event:events"))

                images = self._sports_event_by_name(response, self.event.name)["image"]
                self.assertTrue(images[0].endswith(photo.photo.url))


class EventFeedTests(TestCase):
    def setUp(self):
        # Feed je za cache_page — každý test musí vidět čerstvě vygenerovaný kalendář.
        cache.clear()
        self.club = Club.objects.create(
            team_name="BMX Klub Praha",
            street="Dráhová 1",
            city="Praha",
            zip_code="10000",
            lon=50.072386,
            lng=14.320108,
        )
        self.event = Event.objects.create(
            name="Velká cena Prahy",
            date=date(2026, 6, 20),
            organizer=self.club,
            type_for_ranking="Český pohár",
        )

    def test_feed_includes_address_and_geo_for_navigation(self):
        response = self.client.get(reverse("event:feed"))

        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")
        self.assertIn("LOCATION:Dráhová 1\\, 10000 Praha", content)
        self.assertIn("GEO:50.072386;14.320108", content)

    def test_published_venue_address_takes_precedence_over_organizer(self):
        EventProposition.objects.create(
            event=self.event,
            venue_address="Jiná dráha 2, Praha",
            is_published=True,
        )

        response = self.client.get(reverse("event:feed"))

        content = response.content.decode("utf-8")
        self.assertIn("Jiná dráha 2", content)
        self.assertNotIn("LOCATION:Dráhová 1", content)


class EntryIntegrityCommandTests(TestCase):
    """Pokrývá příkaz check_entry_integrity: detekci osiřelých referencí na
    jezdce a klíčovou garanci, že --fix vynuluje pouze Entry, nikdy Result."""

    BOGUS_RIDER_PK = 999_999_999
    BOGUS_UCI_ID = 88_888_888_888

    def setUp(self):
        from django.core.management import call_command  # noqa: F401

        self.club = Club.objects.create(team_name="Integrity Club")
        self.rider = Rider.objects.create(
            uci_id=12345678901,
            first_name="A",
            last_name="B",
            gender="Muž",
            date_of_birth=date(2018, 1, 1),
            club=self.club,
            is_active=True,
            is_approved=True,
            valid_licence=True,
            class_20="Boys 6",
            class_24="Boys 12 and under",
            class_beginner="Beginners 1",
        )
        self.event = Event.objects.create(name="Integrity race", type_for_ranking="Volný závod")

        # Zdravá registrace na existujícího jezdce.
        self.healthy_entry = Entry.objects.create(event=self.event, rider=self.rider)
        # Osiřelá registrace — rider_id míří na neexistujícího jezdce (bypass ORM).
        self.orphan_entry = Entry.objects.create(event=self.event, rider=self.rider)
        Entry.objects.filter(pk=self.orphan_entry.pk).update(rider_id=self.BOGUS_RIDER_PK)
        # Osiřelý výsledek — rider_id (uci_id) bez odpovídajícího jezdce (zahraniční).
        self.orphan_result = Result.objects.create(event=self.event, last_name="Foreign")
        Result.objects.filter(pk=self.orphan_result.pk).update(rider_id=self.BOGUS_UCI_ID)

    def _run(self, *args):
        from io import StringIO
        from django.core.management import call_command

        out = StringIO()
        call_command("check_entry_integrity", *args, stdout=out, stderr=out)
        return out.getvalue()

    def test_report_detects_orphans_without_modifying_data(self):
        report = self._run()

        self.assertIn("Entry: 1 osiřelých", report)
        self.assertIn("Result: 1 osiřelých", report)
        # Bez --fix se nic nemění.
        self.assertEqual(
            Entry.objects.get(pk=self.orphan_entry.pk).rider_id, self.BOGUS_RIDER_PK
        )
        self.assertEqual(
            Result.objects.get(pk=self.orphan_result.pk).rider_id, self.BOGUS_UCI_ID
        )

    def test_fix_nulls_orphan_entry_but_never_result(self):
        self._run("--fix")

        # Osiřelá Entry vynulována.
        self.assertIsNone(Entry.objects.get(pk=self.orphan_entry.pk).rider_id)
        # Zdravá Entry zůstává nedotčená.
        self.assertEqual(
            Entry.objects.get(pk=self.healthy_entry.pk).rider_id, self.rider.pk
        )
        # Osiřelý Result se NIKDY nevynuluje (uci_id má smysl pro zahraniční jezdce).
        self.assertEqual(
            Result.objects.get(pk=self.orphan_result.pk).rider_id, self.BOGUS_UCI_ID
        )

    def test_clean_database_reports_ok(self):
        Entry.objects.filter(pk=self.orphan_entry.pk).update(rider_id=self.rider.pk)
        Result.objects.filter(pk=self.orphan_result.pk).update(rider_id=self.rider.uci_id)

        report = self._run()

        self.assertIn("Referenční integrita OK", report)


class EventControlSyncTests(TestCase):
    """Stahování centrálně založených jezdců a klubů z Event Control Admin.

    Web je master dat: pull nikdy nepřepíše lokální hodnoty, jen doplní párovací
    ID, zaloguje rozdíly a založí dosud neznámé záznamy.
    """

    def setUp(self):
        self.club = Club.objects.create(team_name="BMX Praha", ico="12345678", city="Praha")
        self.rider = Rider.objects.create(
            uci_id=100000031,
            first_name="Adam",
            last_name="Novák",
            gender="Muž",
            date_of_birth=date(2012, 1, 1),
            club=self.club,
            email="adam@example.com",
            is_active=True,
            is_approved=True,
        )

    def test_vydany_jezdec_nese_klic_klubu(self):
        """`club_external_id` je klíč, po kterém si Event Control jezdce s klubem sváže.

        Do 6. 9. 2026 se neposílal (jen `club_id`), takže centrální registr
        musel párovat podle **jména týmu** — a to selže na každém
        přejmenování i na jiném zápisu („z. s." navíc, jiná mezera).
        Projevilo se to tím, že jezdec v registru klub neměl.
        """
        payload = rider_payload(self.rider)

        self.assertEqual(payload["club_external_id"], str(self.club.id))
        # A musí to být **táž** hodnota, jakou u klubu posíláme jako `id` —
        # jinak se obě strany nepotkají.
        self.assertEqual(payload["club_external_id"], str(club_payload(self.club)["id"]))

    def test_jezdec_bez_klubu_posila_prazdny_klic(self):
        """Prázdno znamená „bez klubu", ne „None" — kontrakt čte řetězce."""
        self.rider.club = None
        self.rider.save(update_fields=["club"])

        self.assertEqual(rider_payload(self.rider)["club_external_id"], "")

    def test_club_matched_by_ico_gets_external_id(self):
        log = sync_clubs([{"id": "EC-10", "team_name": "BMX Praha jiný název", "ico": "12345678"}])

        self.club.refresh_from_db()
        self.assertEqual(self.club.event_control_id, "EC-10")
        self.assertIsNotNone(self.club.event_control_synced)
        self.assertEqual(log.matched, 1)
        self.assertEqual(log.created, 0)
        self.assertEqual(log.conflicts, 1)
        self.assertIn("team_name", log.detail["conflicts"]["BMX Praha"])
        self.assertEqual(self.club.team_name, "BMX Praha")  # lokální název se nepřepisuje

    def test_unknown_club_is_created(self):
        log = sync_clubs([{"id": "EC-99", "team_name": "BMX Ostrava", "ico": "87654321", "city": "Ostrava"}])

        created = Club.objects.get(team_name="BMX Ostrava")
        self.assertEqual(created.event_control_id, "EC-99")
        self.assertEqual(created.ico, "87654321")
        self.assertEqual(log.created, 1)

    def test_club_without_name_is_skipped(self):
        log = sync_clubs([{"id": "EC-100"}])

        self.assertEqual(log.skipped, 1)
        self.assertEqual(log.created, 0)

    def test_rider_matched_by_uci_id_is_not_overwritten(self):
        log = sync_riders([{
            "id": "EC-R1",
            "uci_id": "100 000 031",
            "first_name": "Adamek",
            "last_name": "Novák",
            "sex": "m",
            "date_of_birth": "2012-01-01",
        }])

        self.rider.refresh_from_db()
        self.assertEqual(self.rider.event_control_id, "EC-R1")
        self.assertEqual(self.rider.first_name, "Adam")  # web je master
        self.assertEqual(log.matched, 1)
        self.assertEqual(log.conflicts, 1)
        self.assertIn("first_name", log.detail["conflicts"]["100000031"])

    def test_unknown_rider_is_created_as_unapproved(self):
        log = sync_riders([{
            "id": "EC-R2",
            "uci_id": "100000032",
            "first_name": "Eva",
            "last_name": "Svobodová",
            "sex": "f",
            "date_of_birth": "2011-03-04",
            "nationality": "CZE",
            "club": "BMX Praha",
        }])

        created = Rider.objects.get(uci_id=100000032)
        self.assertEqual(created.event_control_id, "EC-R2")
        self.assertEqual(created.gender, "Žena")
        self.assertEqual(created.club, self.club)
        self.assertFalse(created.is_approved)
        self.assertEqual(created.class_20, "Girls 15")  # doplní pre_save signál
        self.assertEqual(log.created, 1)

    def test_rider_with_incomplete_data_is_skipped(self):
        log = sync_riders([{"id": "EC-R3", "uci_id": "100000033", "first_name": "Bez"}])

        self.assertFalse(Rider.objects.filter(uci_id=100000033).exists())
        self.assertEqual(log.skipped, 1)
        self.assertEqual(log.detail["skipped"][0]["missing"], ["last_name", "date_of_birth", "gender"])

    def test_dry_run_writes_nothing(self):
        log = sync_riders(
            [{"id": "EC-R4", "uci_id": "100000034", "first_name": "Dry", "last_name": "Run",
              "sex": "m", "date_of_birth": "2010-01-01"}],
            dry_run=True,
        )

        self.assertFalse(Rider.objects.filter(uci_id=100000034).exists())
        self.assertEqual(log.created, 1)
        self.assertTrue(log.dry_run)

    def test_pull_is_skipped_without_configuration(self):
        with override_settings(EVENT_CONTROL_ADMIN_URL=""):
            self.assertEqual(pull_from_event_control_admin(), [])

    @override_settings(EVENT_CONTROL_ADMIN_URL="https://ec-admin.example.com/api")
    def test_pull_records_failed_run(self):
        with patch(
            "event.services.event_control_sync.requests.get",
            side_effect=requests.RequestException("timeout"),
        ):
            logs = pull_from_event_control_admin(entities=("clubs",))

        self.assertEqual(len(logs), 1)
        self.assertFalse(logs[0].succeeded)
        self.assertIn("timeout", logs[0].error)

    @override_settings(EVENT_CONTROL_ADMIN_URL="https://ec-admin.example.com/api")
    def test_pull_follows_pagination(self):
        pages = [
            SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {"results": [{"id": "EC-1", "team_name": "BMX Plzeň"}], "next_offset": 1},
            ),
            SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {"results": [{"id": "EC-2", "team_name": "BMX Zlín"}], "next_offset": None},
            ),
        ]
        with patch("event.services.event_control_sync.requests.get", side_effect=pages) as mocked_get:
            logs = pull_from_event_control_admin(entities=("clubs",))

        self.assertEqual(mocked_get.call_count, 2)
        self.assertEqual(logs[0].received, 2)
        self.assertTrue(Club.objects.filter(team_name="BMX Zlín").exists())

    def test_command_imports_from_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
            json.dump([{"id": "EC-500", "team_name": "BMX Tábor"}], handle)
            path = handle.name

        try:
            call_command("sync_event_control", "--entity", "clubs", "--file", path)
        finally:
            os.unlink(path)

        self.assertTrue(Club.objects.filter(team_name="BMX Tábor", event_control_id="EC-500").exists())


class McrClubTeamsEndToEndTests(TestCase):
    """Průchod celým MČR družstev: registrace soupisky → REM soubory → výsledky."""

    def setUp(self):
        self.temp_media_dir = tempfile.TemporaryDirectory()
        self.media_override = override_settings(MEDIA_ROOT=self.temp_media_dir.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)
        self.addCleanup(self.temp_media_dir.cleanup)

        self.club = Club.objects.create(team_name="E2E Club", is_active=True)
        self.manager = User.objects.create_user(
            first_name="Club", last_name="Manager",
            username="e2e_manager", email="e2e_manager@example.com", password="StrongPass123!",
        )
        self.manager.is_active = True
        self.manager.is_club_manager = True
        self.manager.club = self.club
        self.manager.save(update_fields=["is_active", "is_club_manager", "club"])

        self.staff_user = User.objects.create_user(
            first_name="Race", last_name="Admin",
            username="e2e_admin", email="e2e_admin@example.com", password="StrongPass123!",
        )
        self.staff_user.is_active = True
        self.staff_user.is_staff = True
        self.staff_user.save(update_fields=["is_active", "is_staff"])

        self.classes = EntryClasses.objects.create(
            event_name="MČR družstev 2026",
            boys_16="Boys 16",
            cr_boys_15_16="Cruiser Boys 15-16",
        )
        self.event = Event.objects.create(
            name="MČR družstev 2026",
            date=date(2026, 6, 1),
            organizer=self.club,
            reg_open=False,
            type_for_ranking=EventType.MCR_DRUZSTEV,
            classes_and_fees_like=self.classes,
        )
        SeasonSettings.objects.create(year=2026, mcr_club_registration_open=True)

        self.riders = [
            Rider.objects.create(
                uci_id=10200000000 + index,
                first_name=f"Jezdec{index}",
                last_name="Testovací",
                gender="Muž",
                date_of_birth=date(2010, 1, index),
                club=self.club,
                is_active=True,
                is_approved=True,
                valid_licence=True,
                plate=10 + index,
                class_20="Boys 16",
                class_24="Boys 15 and 16",
                transponder_20=f"CHIP20-{index}",
                transponder_24=f"CHIP24-{index}",
            )
            for index in range(1, 5)
        ]

    # ------------------------------------------------------------------ helpers

    def _register_team(self, name="Alpha", rider_24=None):
        payload = {
            "name": name,
            "manager_name": "Manager Alpha",
            "action": "save",
        }
        for index, rider in enumerate(self.riders, start=1):
            payload[f"rider_20_{index}"] = str(rider.id)
        if rider_24 is not None:
            payload["rider_24"] = str(rider_24.id)
        return self.client.post(reverse("club:mcr-club-teams", kwargs={"year": 2026}), payload)

    def _results_tsv(self):
        headers = [
            "EVENT_NAME", "FIRST_NAME", "LAST_NAME", "CLUB", "CLASS", "TEAM", "SEX", "BIRTHDATE",
            "UCIID", "PLATE", "TRANSPONDER", "CLASS_RANKING",
            "MOTO1_GATE", "MOTO1_LANE", "MOTO1_PLACE", "MOTO1_RACE_POINTS", "MOTO1_MOTO_POINTS", "MOTO1_TIME",
            "MOTO2_GATE", "MOTO2_LANE", "MOTO2_PLACE", "MOTO2_RACE_POINTS", "MOTO2_MOTO_POINTS", "MOTO2_TIME",
            "FINAL_GATE", "FINAL_LANE", "FINAL_PLACE", "FINAL_RACE_POINTS", "FINAL_MOTO_POINTS", "FINAL_TIME",
        ]
        lines = ["\t".join(headers)]
        # 20" jízdy: 1.–4. místo v motu, ve finále 1.–4.
        for index, rider in enumerate(self.riders, start=1):
            lines.append("\t".join([
                self.event.name, rider.first_name, rider.last_name, self.club.team_name,
                "Boys 16", "Alpha", "M", "01-01-2010", str(rider.uci_id), str(rider.plate_display),
                rider.transponder_20, str(index),
                "10", str(index), f"{index}st", "", "", "31.5",
                "10", str(index), f"{index}st", "", "", "31.6",
                "10", str(index), f"{index}st", "", "", "31.7",
            ]))
        # Cruiser jízda prvního jezdce — jiná kategorie, samostatný záznam v družstvu.
        cruiser = self.riders[0]
        lines.append("\t".join([
            self.event.name, cruiser.first_name, cruiser.last_name, self.club.team_name,
            "Cruiser Boys 15-16", "Alpha", "M", "01-01-2010", str(cruiser.uci_id),
            str(cruiser.plate_display), cruiser.transponder_24, "1",
            "10", "2", "2st", "", "", "32.5",
            "10", "2", "2st", "", "", "32.6",
            "10", "2", "2st", "", "", "32.7",
        ]))
        return "\n".join(lines) + "\n"

    # -------------------------------------------------------------------- test

    def test_full_mcr_club_teams_flow(self):
        # 1. Manažer klubu přihlásí družstvo — 4 jezdci na 20", první i na 24".
        self.client.force_login(self.manager)
        response = self._register_team(rider_24=self.riders[0])
        self.assertEqual(response.status_code, 302)

        team = McrClubTeam.objects.get(year=2026, club=self.club, name="Alpha")
        self.assertEqual(team.members.count(), 5)
        self.assertEqual(team.members.filter(wheel=McrClubTeamMember.WHEEL_24).count(), 1)

        # 2. Elite jezdec se do 24" nedostane — soupiska zůstane beze změny.
        elite = self.riders[1]
        elite.is_elite = True
        elite.save(update_fields=["is_elite"])
        response = self._register_team(name="Beta", rider_24=elite)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Elite jezdec nesmí startovat v kategorii 24&quot;.')
        self.assertFalse(McrClubTeam.objects.filter(year=2026, name="Beta").exists())
        elite.is_elite = False
        elite.save(update_fields=["is_elite"])

        # 3. Pořadatel uzavře registraci.
        self.client.force_login(self.staff_user)
        response = self.client.post(
            reverse("event:mcr-club-teams-admin", kwargs={"pk": self.event.pk}),
            {"action": "close_registration"},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(SeasonSettings.objects.get(year=2026).mcr_club_registration_open)

        # 4. REM startovka — řádek na každé členství, TEAM je název družstva.
        response = self.client.get(reverse("event:mcr-club-teams-rem-entries", kwargs={"pk": self.event.pk}))
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(BytesIO(b"".join(response.streaming_content))).active
        entries = list(sheet.iter_rows(min_row=2, values_only=True))
        self.assertEqual(len(entries), 5)
        self.assertEqual({row[5] for row in entries}, {"Alpha"})
        self.assertEqual({row[4] for row in entries}, {self.club.team_name})
        categories = sorted(row[17] for row in entries)
        self.assertEqual(categories, ["Boys 16"] * 4 + ["Cruiser Boys 15-16"])

        # 4b. Stejná startovka i z tlačítka "Registrovaní jezdci" na stránce
        # závodu — na MČR družstev se nesmí sáhnout do prázdné tabulky Entry.
        response = self.client.post(
            reverse("event:event-admin", kwargs={"pk": self.event.pk}),
            {"btn-rem-file": "1"},
        )
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(BytesIO(b"".join(response.streaming_content))).active
        button_entries = list(sheet.iter_rows(min_row=2, values_only=True))
        self.assertEqual(len(button_entries), 5)
        self.assertEqual({row[5] for row in button_entries}, {"Alpha"})

        # 5. REM seznam jezdců — jen členové soupisky, dvojnásobný jezdec dvakrát.
        response = self.client.post(
            reverse("event:event-admin", kwargs={"pk": self.event.pk}),
            {"btn-rem-riders-list": "1"},
        )
        self.assertEqual(response.status_code, 200)
        sheet = load_workbook(BytesIO(b"".join(response.streaming_content))).active
        riders_rows = list(sheet.iter_rows(min_row=2, values_only=True))
        self.assertEqual(len(riders_rows), 5)
        self.assertEqual({row[5] for row in riders_rows}, {"Alpha"})
        doubled = [row for row in riders_rows if row[9] == self.riders[0].uci_id]
        self.assertEqual(len(doubled), 2)
        row_20 = next(row for row in doubled if row[19])
        row_24 = next(row for row in doubled if row[21])
        self.assertEqual(row_20[19], "CHIP20-1")
        self.assertIsNone(row_20[21])
        self.assertEqual(row_24[21], "CHIP24-1")
        self.assertIsNone(row_24[19])

        # 6. Pořadatel nahraje TSV výsledky z REM — vzniknou jízdy.
        upload = SimpleUploadedFile(
            "overall_results__race.txt", self._results_tsv().encode("utf-8"), content_type="text/plain"
        )
        response = self.client.post(
            reverse("event:mcr-club-teams-admin", kwargs={"pk": self.event.pk}),
            {"overall_results": upload},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(RaceRun.objects.filter(event=self.event).count(), 15)
        self.assertEqual(RaceRun.objects.filter(event=self.event, is_20=False).count(), 3)

        # 7. Vyhodnocení — body družstva se sečtou přes obě kola.
        from event.views.views_admin import _get_latest_mcr_results_round, _get_mcr_club_results_rows

        self.assertEqual(_get_latest_mcr_results_round(self.event), "FINAL")
        rows = _get_mcr_club_results_rows(self.event, "FINAL")
        self.assertEqual(len(rows), 1)
        result_row = rows[0]
        self.assertEqual(result_row["team"], team)
        self.assertEqual(result_row["active_count"], 5)
        # MOTO 8/7/6/5 za 1.–4. místo, FINAL 22/18/15/13 → 20" jezdci 38/32/27/23,
        # cruiser (2. místo) 7 + 7 + 18 = 32.
        self.assertEqual(result_row["individual_points"], [38, 32, 32, 27, 23])
        self.assertEqual(result_row["points_total"], 152)
        cruiser_result = next(
            item for item in result_row["rider_results"] if item["category"] == "Cruiser Boys 15-16"
        )
        self.assertEqual(cruiser_result["points"], 32)

        # 8. Tisk výsledků a bodovací tabulky projde.
        response = self.client.get(reverse("event:mcr-club-teams-results-pdf", kwargs={"pk": self.event.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")

        response = self.client.get(
            reverse("event:mcr-club-teams-score-table", kwargs={"pk": self.event.pk}),
            {"club_id": str(self.club.id)},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")

        # 9. Soupis družstev pro pořadatele.
        response = self.client.get(reverse("event:mcr-club-teams-roster", kwargs={"pk": self.event.pk}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")


class CreditEntrySafetyTests(TestCase):
    """Storno přihlášky a platba z kreditu — serverová pravidla a auditní stopa."""

    def setUp(self):
        self.user = User.objects.create_user(
            first_name="Safe", last_name="Payer", username="safe_payer",
            email="safe_payer@example.com", password="StrongPass123!",
        )
        self.user.is_active = True
        self.user.save()
        self.club = Club.objects.create(team_name="Safety Club")
        self.event = Event.objects.create(
            name="Safety race",
            date=date.today() + timedelta(days=30),
            organizer=self.club,
            reg_open=True,
            reg_open_from=timezone.now() - timedelta(days=1),
            reg_open_to=timezone.now() + timedelta(days=1),
            type_for_ranking="Volný závod",
        )
        self.rider = Rider.objects.create(
            uci_id=12345678111, first_name="Safe", last_name="Rider", gender="Muž",
            date_of_birth=date(2015, 1, 1), club=self.club, is_active=True, is_approved=True,
        )
        CreditTransaction.objects.create(
            user=self.user, amount=1000, kind=CreditTransaction.Kind.TOPUP, payment_complete=True,
        )

    def paid_entry(self, *, event=None, user=None):
        entry = Entry.objects.create(
            user=user or self.user, event=event or self.event, rider=self.rider,
            is_20=True, class_20="Boys 6", fee_20=400, payment_complete=True,
        )
        debet = DebetTransaction.objects.create(user=user or self.user, entry=entry, amount=400)
        return entry, debet

    def test_web_unregistration_keeps_debet_as_invalid_record_and_refunds(self):
        entry, debet = self.paid_entry()
        self.client.force_login(self.user)

        self.client.post(reverse("event:checkout"), {"btn-change": entry.pk})

        self.assertFalse(Entry.objects.filter(pk=entry.pk).exists())
        debet.refresh_from_db()
        self.assertFalse(debet.payment_valid)
        self.user.refresh_from_db()
        self.assertEqual(self.user.credit, 1000)
        self.assertTrue(
            FinanceAuditLog.objects.filter(target_model="DebetTransaction", target_object_id=debet.pk).exists()
        )

    def test_web_unregistration_rejected_after_deadline(self):
        closed = Event.objects.create(
            name="Closed race", date=date.today() + timedelta(days=3), organizer=self.club,
            reg_open=True, reg_open_from=timezone.now() - timedelta(days=10),
            reg_open_to=timezone.now() - timedelta(days=1), type_for_ranking="Volný závod",
        )
        entry, debet = self.paid_entry(event=closed)
        self.client.force_login(self.user)

        response = self.client.post(reverse("event:checkout"), {"btn-change": entry.pk}, follow=True)

        self.assertTrue(Entry.objects.filter(pk=entry.pk).exists())
        debet.refresh_from_db()
        self.assertTrue(debet.payment_valid)
        self.assertContains(response, "Lhůta pro odhlášení již vypršela.")

    def test_web_unregistration_ignores_other_users_entry(self):
        other = User.objects.create_user(
            first_name="Other", last_name="Owner", username="other_owner",
            email="other_owner@example.com", password="StrongPass123!",
        )
        entry, debet = self.paid_entry(user=other)
        self.client.force_login(self.user)

        self.client.post(reverse("event:checkout"), {"btn-change": entry.pk})

        self.assertTrue(Entry.objects.filter(pk=entry.pk).exists())
        debet.refresh_from_db()
        self.assertTrue(debet.payment_valid)

    def test_api_unregistration_rejected_after_deadline(self):
        closed = Event.objects.create(
            name="Closed API race", date=date.today() + timedelta(days=3), organizer=self.club,
            reg_open=True, reg_open_from=timezone.now() - timedelta(days=10),
            reg_open_to=timezone.now() - timedelta(days=1), type_for_ranking="Volný závod",
        )
        entry, _debet = self.paid_entry(event=closed)
        self.client.force_login(self.user)

        response = self.client.post(reverse("api:entry-cancel", args=[entry.pk]))

        self.assertEqual(response.status_code, 400)
        self.assertTrue(Entry.objects.filter(pk=entry.pk).exists())

    def test_pay_orders_from_credit_never_charges_entry_twice(self):
        from event.views.payment_helpers import pay_orders_from_credit

        entry = Entry.objects.create(
            user=self.user, event=self.event, rider=self.rider,
            is_20=True, class_20="Boys 6", fee_20=400,
        )
        stale_orders = [Entry.objects.get(pk=entry.pk)]

        self.assertTrue(pay_orders_from_credit(user=self.user, orders=stale_orders))
        # Druhé odeslání se zastaralým seznamem objednávek už nic nestrhne.
        self.assertTrue(pay_orders_from_credit(user=self.user, orders=stale_orders))

        self.assertEqual(DebetTransaction.objects.filter(entry=entry, payment_valid=True).count(), 1)
        self.user.refresh_from_db()
        self.assertEqual(self.user.credit, 600)

    def test_pay_orders_from_credit_uses_fresh_balance(self):
        from event.views.payment_helpers import pay_orders_from_credit

        entry = Entry.objects.create(
            user=self.user, event=self.event, rider=self.rider,
            is_20=True, class_20="Boys 6", fee_20=900,
        )
        DebetTransaction.objects.create(user=self.user, amount=500)
        self.user.credit = 1000  # zastaralá hodnota v objektu požadavku

        self.assertFalse(pay_orders_from_credit(user=self.user, orders=[entry]))
        entry.refresh_from_db()
        self.assertFalse(entry.payment_complete)

    @patch("event.views.payment_helpers._construct_stripe_event")
    def test_webhook_returns_500_on_database_error_so_stripe_retries(self, construct_event_mock):
        from django.db import DatabaseError

        construct_event_mock.return_value = {
            "type": "checkout.session.completed",
            "data": {"object": {"id": "cs_db_error", "payment_status": "paid", "metadata": {}}},
        }
        with patch("event.views.payment_helpers.Entry.objects.select_for_update", side_effect=DatabaseError("locked")):
            response = self.client.post(
                reverse("event:stripe-credit-webhook"), data="{}",
                content_type="application/json", HTTP_STRIPE_SIGNATURE="sig_test",
            )

        self.assertEqual(response.status_code, 500)

    @override_settings(STRIPE_ENDPOINT_SECRETS=["whsec_test"])
    def test_webhook_rejects_invalid_signature_with_400(self):
        import stripe

        with patch(
            "event.views.payment_helpers.stripe.Webhook.construct_event",
            side_effect=stripe.SignatureVerificationError("bad signature", "sig_test"),
        ):
            response = self.client.post(
                reverse("event:stripe-credit-webhook"), data="{}",
                content_type="application/json", HTTP_STRIPE_SIGNATURE="sig_test",
            )

        self.assertEqual(response.status_code, 400)

    def test_report_duplicate_debets_lists_overcharged_entry(self):
        entry, _debet = self.paid_entry()
        DebetTransaction.objects.create(user=self.user, entry=entry, amount=400)
        clean_entry, _ = self.paid_entry(event=Event.objects.create(
            name="Clean race", date=date.today() + timedelta(days=20), organizer=self.club,
            type_for_ranking="Volný závod",
        ))
        out = StringIO()

        call_command("report_duplicate_debets", stdout=out)

        output = out.getvalue()
        self.assertIn(f"Přihláška #{entry.pk}", output)
        self.assertIn("přeplatek 400 Kč", output)
        self.assertNotIn(f"Přihláška #{clean_entry.pk}", output)


class BikodyRegistrationSwitchTests(TestCase):
    """Závody od data přechodu se přihlašují jen na BIKODY.COM."""

    def setUp(self):
        self.club = Club.objects.create(team_name="Switch Race Club")
        self.event = Event.objects.create(
            name="Race after switch", date=date.today() + timedelta(days=30), organizer=self.club,
            reg_open=True, reg_open_from=timezone.now() - timedelta(days=1),
            reg_open_to=timezone.now() + timedelta(days=10), type_for_ranking="Volný závod",
        )

    def test_registration_closes_for_events_on_or_after_switch(self):
        from event.services.registration_status import can_register

        with override_settings(WEB_REGISTRATION_END_DATE=self.event.date.isoformat()):
            self.assertFalse(can_register(self.event))
        with override_settings(WEB_REGISTRATION_END_DATE=(self.event.date + timedelta(days=1)).isoformat()):
            self.assertTrue(can_register(self.event))

    @override_settings(BIKODY_URL="https://bikody.test")
    def test_event_detail_links_to_bikody(self):
        with override_settings(WEB_REGISTRATION_END_DATE=(date.today() + timedelta(days=10)).isoformat()):
            response = self.client.get(reverse("event:event-detail", args=[self.event.pk]))

        self.assertContains(response, "Registrace na BIKODY.COM")
        self.assertContains(response, 'href="https://bikody.test"', html=False)
        self.assertNotContains(response, reverse("event:entry", args=[self.event.pk]))

    def test_api_entry_is_refused_after_switch(self):
        user = User.objects.create_user(
            first_name="Api", last_name="Switch", username="api_switch",
            email="api_switch@example.com", password="StrongPass123!",
        )
        user.is_active = True
        user.save()
        self.client.force_login(user)

        with override_settings(WEB_REGISTRATION_END_DATE=(date.today() + timedelta(days=10)).isoformat()):
            response = self.client.post(reverse("api:event-enter", args=[self.event.pk]), {"rider_uci_id": 1})

        self.assertEqual(response.status_code, 400)


class CreditTopUpEndTests(TestCase):
    """Po CREDIT_TOPUP_LAST_DATE už kredit dobít nejde (web ani API)."""

    def setUp(self):
        self.user = User.objects.create_user(
            first_name="Top", last_name="Up", username="topup_user",
            email="topup@example.com", password="StrongPass123!",
        )
        self.user.is_active = True
        self.user.save()
        self.client.force_login(self.user)
        self.yesterday = (date.today() - timedelta(days=1)).isoformat()
        self.today = date.today().isoformat()

    def test_web_topup_is_refused_after_last_date(self):
        with override_settings(CREDIT_TOPUP_LAST_DATE=self.yesterday), \
                patch("event.views.views_payment.stripe.checkout.Session.create") as create_session:
            response = self.client.post(reverse("event:credit"), {"price": "500"}, follow=True)

        create_session.assert_not_called()
        self.assertFalse(CreditTransaction.objects.filter(user=self.user).exists())
        self.assertContains(response, "Dobíjení kreditu bylo ukončeno.")
        self.assertNotContains(response, 'name="price"', html=False)

    def test_web_topup_form_is_offered_on_last_day_with_notice(self):
        with override_settings(CREDIT_TOPUP_LAST_DATE=self.today):
            response = self.client.get(reverse("event:credit"))

        self.assertContains(response, 'name="price"', html=False)
        self.assertContains(response, "Kredit lze dobít naposledy")

    def test_api_topup_is_refused_after_last_date(self):
        with override_settings(CREDIT_TOPUP_LAST_DATE=self.yesterday), \
                patch("api.views.auth.stripe.checkout.Session.create") as create_session:
            response = self.client.post(reverse("api:credit-topup"), {"amount": 500})

        create_session.assert_not_called()
        self.assertEqual(response.status_code, 400)
        self.assertIn("Dobíjení kreditu bylo ukončeno", response.json()["detail"])
