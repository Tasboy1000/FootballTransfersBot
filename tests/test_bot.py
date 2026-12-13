import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bot


class BotTests(unittest.TestCase):
    def test_normalize_url_removes_tracking_and_fragment(self):
        self.assertEqual(
            bot.normalize_url("HTTPS://News.Example/story/?utm_source=rss&id=3#top"),
            "https://news.example/story?id=3",
        )

    def test_html_text_ignores_scripts_and_finds_images(self):
        text, images = bot.html_text(
            '<p>Transfer <b>update</b></p><script>ignore me</script>'
            '<img src="https://img.example/photo.jpg">'
        )
        self.assertEqual(text, "Transfer update")
        self.assertEqual(images, ["https://img.example/photo.jpg"])

    def test_parse_feed_reads_rss_image_and_skips_old_entries(self):
        now = bot.parse_date("Sat, 13 Dec 2026 10:00:00 GMT") + 3600
        xml_data = b"""<rss version="2.0"><channel>
          <item><title>Midfielder joins City</title><link>https://news.example/a</link>
            <guid>story-a</guid><pubDate>Sat, 13 Dec 2026 10:00:00 GMT</pubDate>
            <description><![CDATA[<p>Deal agreed.</p>]]></description>
            <enclosure url="https://images.example/a.jpg" type="image/jpeg"/>
          </item>
          <item><title>Old story</title><link>https://news.example/old</link>
            <pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate></item>
        </channel></rss>"""
        articles = bot.parse_feed(xml_data, "https://news.example/rss", now)
        self.assertEqual(len(articles), 1)
        self.assertEqual(articles[0]["description"], "Deal agreed.")
        self.assertEqual(articles[0]["content"], "Deal agreed.")
        self.assertEqual(articles[0]["image"], "https://images.example/a.jpg")

    def test_load_history_expires_entries_after_24_hours(self):
        now = 100_000
        old_entry = {"key": "old", "expires_at": now}
        active_entry = {"key": "active", "expires_at": now + 1}
        with tempfile.TemporaryDirectory() as temporary_directory:
            history_path = Path(temporary_directory) / "history.json"
            history_path.write_text(
                json.dumps({"entries": [old_entry, active_entry]}), encoding="utf-8"
            )
            with patch.object(bot, "HISTORY_PATH", history_path):
                entries, pruned = bot.load_history(now)
        self.assertTrue(pruned)
        self.assertEqual([entry["key"] for entry in entries], ["active"])

    def test_load_dotenv_sets_values_without_overriding_environment(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            env_path = Path(temporary_directory) / ".env"
            env_path.write_text(
                "# comment\nTELEGRAM_BOT_TOKEN='abc'\nDEEPSEEK_API_KEY=keep\n",
                encoding="utf-8",
            )
            with patch.dict(
                bot.os.environ, {"DEEPSEEK_API_KEY": "existing"}, clear=False
            ):
                bot.load_dotenv(env_path)
                self.assertEqual(bot.os.environ["TELEGRAM_BOT_TOKEN"], "abc")
                self.assertEqual(bot.os.environ["DEEPSEEK_API_KEY"], "existing")
                del bot.os.environ["TELEGRAM_BOT_TOKEN"]


    def test_parse_feed_finds_image_inside_content_encoded(self):
        now = bot.parse_date("Sun, 13 Dec 2026 09:07:32 GMT") + 3600
        xml_data = b"""<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
          <channel><item><title>Derby preview</title><link>https://news.example/derby</link>
            <pubDate>Sun, 13 Dec 2026 09:07:32 GMT</pubDate>
            <content:encoded><![CDATA[<p>Team news ahead of the derby.</p>
              <p><img src="https://media.example/derby.jpeg"></p>]]></content:encoded>
          </item></channel></rss>"""
        articles = bot.parse_feed(xml_data, "https://news.example/rss", now)
        self.assertEqual(len(articles), 1)
        self.assertEqual(articles[0]["description"], "Team news ahead of the derby.")
        self.assertEqual(articles[0]["image"], "https://media.example/derby.jpeg")

    def test_summarize_uses_deepseek_flash_and_retries_invalid_json(self):
        article = {
            "key": "a",
            "title": "Striker joins United",
            "description": "Short feed text.",
            "content": "The striker signed a four-year deal after a medical.",
            "link": "https://news.example/a",
            "image": "https://images.example/a.jpg",
            "published_at": 0,
        }
        invalid = {"choices": [{"message": {"content": " "}}]}
        valid = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "is_news": True,
                                "duplicate": False,
                                "summary": "Done deal ⚽",
                            }
                        )
                    }
                }
            ]
        }
        with patch.object(bot, "http_json", side_effect=[invalid, valid]) as request:
            with patch.dict(bot.os.environ, {"DEEPSEEK_MODEL": "deepseek-flash"}):
                is_news, duplicate, summary, poll = bot.summarize_article(
                    article, [], "key"
                )
        self.assertTrue(is_news)
        self.assertFalse(duplicate)
        self.assertEqual(summary, "Done deal ⚽")
        self.assertIsNone(poll)
        self.assertEqual(request.call_count, 2)
        body = request.call_args_list[0].args[1]
        self.assertEqual(body["model"], "deepseek-flash")
        self.assertEqual(body["thinking"], {"type": "disabled"})
        sent = json.loads(body["messages"][1]["content"])
        self.assertEqual(sent["new_item"]["content"], article["content"])

    def test_strip_promotions_removes_app_and_subscription_pitches(self):
        text = (
            "The deal is agreed. DOWNLOAD THE OFFICIAL CAUGHTOFFSIDE APP FOR ALL THE "
            "LATEST & BREAKING UPDATES – STRAIGHT TO YOUR PHONE! Subscribe to our newsletter."
        )
        self.assertEqual(bot.strip_promotions(text), "The deal is agreed.")

    def test_non_news_titles_are_rejected(self):
        self.assertTrue(
            bot.looks_like_non_news(
                "talkSPORT tips – Best football bets and expert advice for Sunday",
                "https://talksport.com/football/2026/12/13/best-bets/",
            )
        )
        self.assertTrue(
            bot.looks_like_non_news(
                "How to watch Arsenal vs Chelsea", "https://news.example/how-to-watch"
            )
        )
        self.assertTrue(
            bot.looks_like_non_news(
                "Women's Super League: Arsenal beat Chelsea", "https://news.example/wsl-arsenal"
            )
        )
        self.assertTrue(
            bot.looks_like_non_news(
                "Matildas name squad for friendly", "https://news.example/matildas-squad"
            )
        )
        self.assertTrue(
            bot.looks_like_non_news(
                "Cricket: England seal series win", "https://news.example/cricket-series"
            )
        )
        self.assertTrue(
            bot.looks_like_non_news(
                "Rory McIlroy wins golf title", "https://news.example/golf-title"
            )
        )
        self.assertFalse(
            bot.looks_like_non_news(
                "Arsenal agree deal for midfielder", "https://news.example/arsenal-deal"
            )
        )

    def test_titles_similar_detects_repeat_story_from_another_outlet(self):
        self.assertTrue(
            bot.titles_similar(
                "Roma director D'Amico: January won't be easy",
                "Roma director D’Amico says January won’t be easy",
            )
        )
        self.assertFalse(
            bot.titles_similar(
                "Arsenal agree deal for midfielder",
                "Chelsea sack manager after defeat",
            )
        )

    def test_parse_article_page_extracts_full_text_and_og_image(self):
        page = b"""<html><head>
          <meta property="og:image" content="/images/hero.jpg">
          <script type="application/ld+json">
          {"@type":"NewsArticle","articleBody":"Full body from structured data. "}</script>
          </head><body><nav>Home | Transfers</nav><article>
          <h2>United seal the deal</h2>
          <p>The midfielder completed his medical on Saturday.</p>
          <p>DOWNLOAD THE OFFICIAL APP FOR ALL THE LATEST UPDATES.</p>
          <p>He signed a four-year contract.</p>
          </article><footer>Follow us on social media</footer></body></html>"""
        result = bot.parse_article_page(page, "https://news.example/story")
        self.assertIn("completed his medical", result["content"])
        self.assertIn("four-year contract", result["content"])
        self.assertNotIn("DOWNLOAD THE OFFICIAL APP", result["content"])
        self.assertEqual(result["image"], "https://news.example/images/hero.jpg")

    def test_caption_contains_headline_without_source_link(self):
        caption = bot.build_caption(
            {"title": "United seal deal", "link": "https://news.example/a"},
            "Midfielder signs ⚽",
        )
        self.assertIn("<b>United seal deal</b>", caption)
        self.assertIn("Midfielder signs ⚽", caption)
        self.assertNotIn("Source", caption)
        self.assertNotIn("news.example", caption)
        self.assertLessEqual(len(caption), bot.MAX_CAPTION_LENGTH)

    def test_validate_poll_accepts_clean_poll_and_rejects_invalid(self):
        poll = bot.validate_poll(
            {"question": " Who should sign him? ", "options": ["Arsenal", "Juventus", "Arsenal"]}
        )
        self.assertEqual(
            poll, {"question": "Who should sign him?", "options": ["Arsenal", "Juventus"]}
        )
        self.assertIsNone(bot.validate_poll(None))
        self.assertIsNone(bot.validate_poll({"question": "Only one?", "options": ["A"]}))
        self.assertIsNone(bot.validate_poll({"question": "", "options": ["A", "B"]}))

    def test_polls_similar_blocks_same_idea_within_a_day(self):
        first = {"question": "Who should sign him?", "options": ["Arsenal", "Juventus"]}
        self.assertTrue(
            bot.polls_similar(
                {"question": "Who should sign him now?", "options": ["Arsenal", "Juventus"]},
                first,
            )
        )
        self.assertFalse(
            bot.polls_similar(
                {"question": "Will City win the title?", "options": ["Yes", "No"]}, first
            )
        )

    def test_posted_history_stores_poll_question(self):
        article = {"key": "a", "title": "Story", "link": "https://news.example/a"}
        poll = {"question": "Who wins?", "options": ["A", "B"]}
        entry = bot.history_entry(article, 100, "posted", "Summary", poll)
        self.assertEqual(entry["poll"], poll)

    def test_telegram_send_poll_posts_anonymous_single_choice_poll(self):
        poll = {"question": "Who wins?", "options": ["Arsenal", "Juventus"]}
        with patch.object(
            bot, "http_json", return_value={"ok": True}
        ) as request:
            bot.telegram_send_poll(poll, "token", "@channel")
        body = request.call_args.args[1]
        self.assertEqual(body["question"], "Who wins?")
        self.assertEqual(body["options"], ["Arsenal", "Juventus"])
        self.assertTrue(body["is_anonymous"])
        self.assertFalse(body["allows_multiple_answers"])

    def test_run_skips_articles_without_images(self):
        article = {
            "key": "no-image",
            "title": "United seal deal",
            "description": "Text only.",
            "content": "Text only.",
            "link": "https://news.example/a",
            "image": "",
            "published_at": 0,
        }
        with tempfile.TemporaryDirectory() as temporary_directory:
            history_path = Path(temporary_directory) / "history.json"
            with patch.object(bot, "HISTORY_PATH", history_path), patch.object(
                bot, "fetch_feed", return_value=[article]
            ), patch.object(bot, "enrich_article", return_value=False), patch.object(
                bot, "summarize_article"
            ) as summarize, patch.object(bot, "telegram_post") as post, patch.dict(
                bot.os.environ,
                {
                    "RSS_FEEDS": '["https://news.example/rss"]',
                    "TELEGRAM_BOT_TOKEN": "1:test",
                    "TELEGRAM_CHANNEL_ID": "@channel",
                    "DEEPSEEK_API_KEY": "sk-test",
                },
            ):
                bot.run()
            entries = json.loads(history_path.read_text(encoding="utf-8"))["entries"]
        summarize.assert_not_called()
        post.assert_not_called()
        self.assertEqual(entries[0]["status"], "no_image")


if __name__ == "__main__":
    unittest.main()
