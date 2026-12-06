from datetime import date
import json
import tempfile
from unittest.mock import patch

from accounts.models import Account
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.cache import cache
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils.translation import override
from django_ckeditor_5.widgets import CKEditor5Widget
from .admin import DownloadsAdminForm, NewsAdminForm
from .models import Downloads, News, Tag
from event.models import SeasonSettings


class RulesViewTests(TestCase):
    def test_rules_view_uses_transponder_price_from_current_season(self):
        SeasonSettings.objects.create(
            year=date.today().year,
            transponder_price=2450,
        )

        response = self.client.get(reverse("news:rules"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "2450 Kč")


class NewsModelTests(TestCase):
    def test_get_absolute_url_uses_slug(self):
        article = News.objects.create(
            title="Clanek se slugem",
            content="Obsah",
            published=True,
        )

        self.assertEqual(
            article.get_absolute_url(),
            reverse("news:news-detail", kwargs={"slug": article.slug}),
        )

    def test_get_structured_data_uses_account_name_without_get_full_name(self):
        author = Account.objects.create_user(
            first_name="Jan",
            last_name="Novák",
            username="jan.novak",
            email="jan@example.com",
            password="test12345",
        )
        article = News.objects.create(
            title="Clanek se autorem",
            content="Obsah",
            published=True,
            created=author,
        )

        structured_data = json.loads(article.get_structured_data())

        self.assertEqual(structured_data["author"][0]["name"], "Jan Novák")

    @patch("news.models.enqueue_article_translation")
    @patch("news.models.enqueue_article_tts")
    def test_save_enqueues_translations_for_published_article_without_audio(self, mock_enqueue_tts, mock_enqueue_translation):
        with self.captureOnCommitCallbacks(execute=True):
            article = News.objects.create(
                title="Testovací článek pro překlad",
                content="Nějaký obsah.",
                published=True,
                published_audio=False,
            )

        self.assertEqual(article.slug, "testovaci-clanek-pro-preklad")
        mock_enqueue_translation.assert_called_once_with(article.pk)
        mock_enqueue_tts.assert_not_called()

    @patch("news.models.enqueue_article_translation")
    def test_publishing_homepage_article_invalidates_homepage_cache(self, _enqueue_translation):
        cache.clear()
        first_response = self.client.get(reverse("news:homepage"))
        self.assertNotContains(first_response, "Čerstvá zpráva")

        with self.captureOnCommitCallbacks(execute=True):
            News.objects.create(
                title="Čerstvá zpráva",
                perex="Nový obsah",
                content="Text článku",
                published=True,
                on_homepage=True,
            )

        second_response = self.client.get(reverse("news:homepage"))
        self.assertContains(second_response, "Čerstvá zpráva")

    @patch("news.models.enqueue_article_translation")
    def test_enabling_existing_article_on_homepage_invalidates_cache(self, _enqueue_translation):
        with self.captureOnCommitCallbacks(execute=True):
            article = News.objects.create(
                title="Dodatečně připnutý článek",
                perex="Nový obsah",
                content="Text článku",
                published=True,
                on_homepage=False,
            )

        cache.clear()
        first_response = self.client.get(reverse("news:homepage"))
        self.assertNotContains(first_response, "Dodatečně připnutý článek")

        article.on_homepage = True
        with self.captureOnCommitCallbacks(execute=True):
            article.save(update_fields=["on_homepage"])

        second_response = self.client.get(reverse("news:homepage"))
        self.assertContains(second_response, "Dodatečně připnutý článek")

    @patch("news.models.enqueue_article_translation")
    @patch("news.models.enqueue_article_tts")
    def test_save_enqueues_both_translation_and_tts_when_audio_enabled(self, mock_enqueue_tts, mock_enqueue_translation):
        with self.captureOnCommitCallbacks(execute=True):
            article = News.objects.create(
                title="Publikovaný článek s audiem",
                content="Nějaký obsah.",
                published=True,
                published_audio=True,
            )

        mock_enqueue_translation.assert_called_once_with(article.pk)
        mock_enqueue_tts.assert_called_once_with(article.pk)


class NewsDetailCanonicalUrlTests(TestCase):
    def test_numeric_legacy_url_redirects_to_slug(self):
        article = News.objects.create(
            title="Stary odkaz",
            content="Obsah",
            published=True,
        )

        response = self.client.get(
            reverse("news:news-detail", kwargs={"slug": str(article.pk)})
        )

        self.assertEqual(response.status_code, 301)
        self.assertEqual(response.headers["Location"], article.get_absolute_url())


class NewsAdminFormTests(TestCase):
    def test_news_admin_form_uses_ckeditor5_widgets(self):
        form = NewsAdminForm()

        self.assertIsInstance(form.fields["perex"].widget, CKEditor5Widget)
        self.assertIsInstance(form.fields["content"].widget, CKEditor5Widget)

    def test_downloads_admin_form_uses_ckeditor5_widget(self):
        form = DownloadsAdminForm()

        self.assertIsInstance(form.fields["description"].widget, CKEditor5Widget)


class NewsAdminAuthorTests(TestCase):
    def setUp(self):
        self.admin_user = Account.objects.create_superuser(
            first_name="Admin",
            last_name="Redaktor",
            username="admin-redaktor",
            email="admin-redaktor@example.com",
            password="pass12345",
        )
        self.author = Account.objects.create_user(
            first_name="Jana",
            last_name="Autorová",
            username="jana-autorova",
            email="jana@example.com",
            password="pass12345",
        )
        self.client.force_login(self.admin_user)

    def test_add_form_offers_author_autocomplete_defaulting_to_current_user(self):
        response = self.client.get(reverse("admin:news_news_add"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Autor článku")
        field = response.context["adminform"].form.fields["created"]
        self.assertEqual(field.widget.widget.__class__.__name__, "AutocompleteSelect")
        self.assertEqual(response.context["adminform"].form.initial["created"], self.admin_user.pk)
        fields = [f for fieldset in response.context["adminform"] for line in fieldset for f in line]
        names = [f.field.name for f in fields if hasattr(f.field, "name")]
        self.assertLess(names.index("created"), names.index("perex"))

    def test_author_autocomplete_finds_account_by_last_name(self):
        response = self.client.get(
            reverse("admin:autocomplete"),
            {"app_label": "news", "model_name": "news", "field_name": "created", "term": "Autorová"},
        )

        self.assertEqual(response.status_code, 200)
        ids = [item["id"] for item in response.json()["results"]]
        self.assertIn(str(self.author.pk), ids)

    def test_changing_author_in_admin_is_saved(self):
        article = News.objects.create(title="Článek s autorem", published=False)
        form = NewsAdminForm(instance=article)
        data = {name: form.initial.get(name) for name in form.fields}
        data = {k: v for k, v in data.items() if v is not None and k not in ("tags",)}
        tag = Tag.objects.create(caption="Novinky")
        data.update({"title": "Článek s autorem", "created": self.author.pk, "tags": [tag.pk]})
        bound = NewsAdminForm(data=data, instance=article)

        self.assertTrue(bound.is_valid(), bound.errors)
        bound.save()
        article.refresh_from_db()
        self.assertEqual(article.created, self.author)


class RichTextSanitizationTests(TestCase):
    def test_news_save_sanitizes_dangerous_html_but_keeps_safe_link(self):
        article = News.objects.create(
            title="Sanitized article",
            perex='<p>Ok</p><script>alert(1)</script><a href="javascript:alert(1)">bad</a>',
            content='<p>Video <a href="https://www.youtube.com/watch?v=abc" target="_blank">YouTube</a></p>',
            published=False,
        )

        self.assertNotIn("<script", article.perex)
        self.assertNotIn("javascript:", article.perex)
        self.assertIn('href="https://www.youtube.com/watch?v=abc"', article.content)
        self.assertIn('rel="noopener noreferrer"', article.content)

    def test_downloads_save_keeps_image_and_removes_unsafe_attributes(self):
        document = Downloads.objects.create(
            title="Document",
            description='<figure class="image"><img src="/media/proposition_uploads/test.png" onerror="alert(1)" alt="Poster"></figure>',
            published=True,
        )

        self.assertIn('src="/media/proposition_uploads/test.png"', document.description)
        self.assertIn('alt="Poster"', document.description)
        self.assertNotIn("onerror", document.description)


class RichTextRenderSafetyTests(TestCase):
    def test_homepage_view_sanitizes_historical_news_prefix(self):
        article = News.objects.create(
            title="Unsafe homepage article",
            perex="<p>safe</p>",
            content="<p>body</p>",
            published=True,
            on_homepage=True,
        )
        News.objects.filter(pk=article.pk).update(
            perex='<p>safe</p><script>alert(1)</script><a href="javascript:alert(1)">bad</a>'
        )

        response = self.client.get(reverse("news:homepage"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "<script>alert(1)</script>", html=False)
        self.assertNotContains(response, "javascript:alert(1)", html=False)

    def test_news_detail_view_falls_back_to_czech_when_translation_is_missing(self):
        article = News.objects.create(
            title="Český titulek",
            perex="<p>Český perex</p>",
            content="<p>Český obsah</p>",
            published=True,
            title_en="",
            perex_en="",
            content_en="",
        )

        with override("en"):
            response = self.client.get(article.get_absolute_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Český titulek")
        self.assertContains(response, "Český obsah")


class DownloadsFileDownloadTests(TestCase):
    def setUp(self):
        self.temp_media_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_media_dir.cleanup)
        self.media_override = self.settings(MEDIA_ROOT=self.temp_media_dir.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)

    def test_download_file_view_serves_uploaded_document(self):
        document = Downloads.objects.create(
            title="Rulebook",
            description="desc",
            published=True,
            path=SimpleUploadedFile("rulebook.pdf", b"%PDF-test", content_type="application/pdf"),
        )

        response = self.client.get(reverse("news:download_file", kwargs={"pk": document.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertIn("rulebook.pdf", response["Content-Disposition"])
        document.refresh_from_db()
        self.assertEqual(document.downloads_count, 1)

    def test_news_detail_view_sanitizes_historical_news_content(self):
        article = News.objects.create(
            title="Unsafe detail article",
            perex="<p>prefix</p>",
            content="<p>body</p>",
            published=True,
        )
        News.objects.filter(pk=article.pk).update(
            content='<p>body</p><script>alert(1)</script><img src="/x" onerror="alert(1)">'
        )

        response = self.client.get(article.get_absolute_url())

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "<script>alert(1)</script>", html=False)
        self.assertNotContains(response, "onerror", html=False)

    def test_downloads_view_sanitizes_historical_document_description(self):
        document = Downloads.objects.create(
            title="Unsafe document",
            description="<p>desc</p>",
            published=True,
        )
        Downloads.objects.filter(pk=document.pk).update(
            description='<p>desc</p><script>alert(1)</script><a href="javascript:alert(1)">bad</a>'
        )

        response = self.client.get(reverse("news:downloads"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "<script>alert(1)</script>", html=False)
        self.assertNotContains(response, "javascript:alert(1)", html=False)


class UnpublishedNewsVisibilityTests(TestCase):
    def setUp(self):
        self.draft = News.objects.create(title="Rozpracovany clanek", content="Tajne", published=False)

    def test_unpublished_article_is_hidden_from_public(self):
        response = self.client.get(reverse("news:news-detail", kwargs={"slug": self.draft.slug or str(self.draft.pk)}))
        self.assertEqual(response.status_code, 404)

    def test_unpublished_article_is_hidden_when_accessed_by_id(self):
        response = self.client.get(reverse("news:news-detail", kwargs={"slug": str(self.draft.pk)}))
        self.assertEqual(response.status_code, 404)

    def test_staff_can_preview_unpublished_article_without_counting_view(self):
        staff = Account.objects.create_user(
            first_name="Red", last_name="Aktor", username="redaktor",
            email="redaktor@example.com", password="test12345",
        )
        staff.is_staff = True
        staff.is_active = True
        staff.save()
        self.client.force_login(staff)

        response = self.client.get(reverse("news:news-detail", kwargs={"slug": self.draft.slug or str(self.draft.pk)}))

        self.assertEqual(response.status_code, 200)
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.view_count, 0)


@patch("news.models.enqueue_article_translation")
@patch("news.models.enqueue_article_tts")
class ScheduledNewsPublishingTests(TestCase):
    """Článek s ``publish_at`` v budoucnu je až do té doby skrytý; push jde v čase zveřejnění."""

    def setUp(self):
        from django.utils import timezone
        self.now = timezone.now()
        cache.clear()

    def _article(self, **kwargs):
        from datetime import timedelta
        defaults = dict(
            title="Naplanovany clanek", content="Obsah", published=True,
            publish_in_app=True, on_homepage=True,
            publish_at=self.now + timedelta(hours=2),
        )
        defaults.update(kwargs)
        with self.captureOnCommitCallbacks(execute=True):
            return News.objects.create(**defaults)

    def _staff(self):
        staff = Account.objects.create_user(
            first_name="Red", last_name="Aktor", username="redaktor2",
            email="redaktor2@example.com", password="test12345",
        )
        staff.is_staff = True
        staff.is_active = True
        staff.save()
        return staff

    def test_future_article_is_hidden_everywhere_until_publish_at(self, _tts, _tr):
        from datetime import timedelta
        with patch("news.tasks.send_push_task.delay") as push:
            article = self._article()
        push.assert_not_called()
        self.assertTrue(article.is_scheduled)
        self.assertTrue(article.publish_pending)

        self.assertNotIn(article, News.objects.visible())
        self.assertIn(article, News.objects.visible(now=self.now + timedelta(hours=3)))
        self.assertEqual(News.sum_of_news(), 0)

        detail = reverse("news:news-detail", kwargs={"slug": article.slug})
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertNotContains(self.client.get(reverse("news:news-list")), "Naplanovany clanek")
        self.assertNotContains(self.client.get(reverse("news:homepage")), "Naplanovany clanek")
        self.assertNotIn("Naplanovany clanek", self.client.get("/api/v1/news/").content.decode())
        self.assertNotIn(article.slug, self.client.get("/sitemap.xml").content.decode())

    def test_publish_date_follows_publish_at(self, _tts, _tr):
        from django.utils import timezone
        article = self._article()
        self.assertEqual(article.publish_date, timezone.localdate(article.publish_at))

    def test_past_publish_at_is_visible_immediately(self, _tts, _tr):
        from datetime import timedelta
        with patch("news.tasks.send_push_task.delay") as push:
            article = self._article(publish_at=self.now - timedelta(minutes=1))
        push.assert_called_once_with(article.pk)
        self.assertFalse(article.publish_pending)
        self.assertEqual(self.client.get(reverse("news:news-detail", kwargs={"slug": article.slug})).status_code, 200)

    def test_staff_preview_shows_schedule_banner(self, _tts, _tr):
        article = self._article()
        self.client.force_login(self._staff())
        response = self.client.get(reverse("news:news-detail", kwargs={"slug": article.slug}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "článek se zveřejní")
        article.refresh_from_db()
        self.assertEqual(article.view_count, 0)

    def test_publish_due_news_sends_push_once_and_clears_cache(self, _tts, _tr):
        from datetime import timedelta
        from news.cache import homepage_data_cache_key
        from news.models import publish_due_news

        article = self._article()
        not_due = self._article(title="Pozdejsi", slug="pozdejsi", publish_at=self.now + timedelta(days=2))
        cache.set(homepage_data_cache_key(), {"stale": True})
        cache.set("news_list_count", 0)

        with patch("news.tasks.send_push_task.delay") as push:
            self.assertEqual(publish_due_news(now=self.now + timedelta(hours=3)), 1)
            self.assertEqual(publish_due_news(now=self.now + timedelta(hours=3)), 0)
        push.assert_called_once_with(article.pk)

        article.refresh_from_db()
        not_due.refresh_from_db()
        self.assertFalse(article.publish_pending)
        self.assertTrue(not_due.publish_pending)
        self.assertIsNone(cache.get(homepage_data_cache_key()))
        self.assertIsNone(cache.get("news_list_count"))

    def test_publish_due_news_without_app_skips_push(self, _tts, _tr):
        from datetime import timedelta
        from news.models import publish_due_news
        self._article(publish_in_app=False)
        with patch("news.tasks.send_push_task.delay") as push:
            self.assertEqual(publish_due_news(now=self.now + timedelta(hours=3)), 1)
        push.assert_not_called()

    def test_moving_schedule_to_past_publishes_and_pushes_on_save(self, _tts, _tr):
        from datetime import timedelta
        article = self._article()
        article.publish_at = self.now - timedelta(minutes=5)
        with patch("news.tasks.send_push_task.delay") as push, self.captureOnCommitCallbacks(execute=True):
            article.save()
        push.assert_called_once_with(article.pk)
        self.assertFalse(article.publish_pending)

    def test_unpublished_article_with_publish_at_is_not_pending(self, _tts, _tr):
        article = self._article(published=False)
        self.assertFalse(article.publish_pending)
        self.assertFalse(article.is_scheduled)


@patch("news.models.enqueue_article_translation")
class PublishedAudioToggleTests(TestCase):
    """Přechody published_audio se musí poznat i u článku čerstvě načteného z DB
    (admin), ne jen u instance, která už jednou prošla save()."""

    def _article(self, **kwargs):
        with patch("news.models.enqueue_article_tts"), self.captureOnCommitCallbacks(execute=True):
            article = News.objects.create(title="Audio clanek", content="Obsah", published=True, **kwargs)
        return News.objects.get(pk=article.pk)

    def test_disabling_audio_on_fresh_instance_deletes_audio(self, _tr):
        article = self._article(published_audio=True)
        article.published_audio = False
        with patch("news.tasks.delete_audio_task.delay") as delete_audio, self.captureOnCommitCallbacks(execute=True):
            article.save()
        delete_audio.assert_called_once_with(article.pk)

    def test_enabling_audio_on_fresh_instance_generates_audio(self, _tr):
        article = self._article(published_audio=False)
        News.objects.filter(pk=article.pk).update(audio_file="audio/news/stare.mp3")
        article = News.objects.get(pk=article.pk)
        article.published_audio = True
        with patch("news.models.enqueue_article_tts") as tts, self.captureOnCommitCallbacks(execute=True):
            article.save()
        tts.assert_called_once_with(article.pk)


class NewsSchemaCleanupMigrationTests(TransactionTestCase):
    def test_drop_legacy_columns_removes_only_known_leftovers(self):
        import importlib
        from django.apps import apps as global_apps
        from django.db import connection

        migration = importlib.import_module("news.migrations.0050_news_schema_cleanup")
        with connection.schema_editor() as editor:
            editor.execute('ALTER TABLE "news_news" ADD COLUMN "audio_hash_en" varchar(64) NULL')
            editor.execute('ALTER TABLE "news_news" ADD COLUMN "neznamy_sloupec" varchar(10) NULL')
            migration.drop_legacy_columns(global_apps, editor)
            migration.fill_null_text_columns(global_apps, editor)
            with connection.cursor() as cursor:
                columns = {c.name for c in connection.introspection.get_table_description(cursor, "news_news")}
            editor.execute('ALTER TABLE "news_news" DROP COLUMN "neznamy_sloupec"')
        self.assertNotIn("audio_hash_en", columns)
        self.assertIn("neznamy_sloupec", columns)
        self.assertIn("title_pl", columns)
