import unittest
from types import SimpleNamespace

from bot.services.shorts_plot import post_overview, story_caption, story_sentences


class ShortsStoryGateTests(unittest.TestCase):
    def test_empty_title_and_instruction_are_not_a_story(self):
        for value in (None, "", "  ", "Криминал.", "...", "Криминал. Введи название и включи напоминание."):
            self.assertFalse(story_sentences("Криминал", value), repr(value))

    def test_story_is_retained_but_follow_instruction_is_not(self):
        story = "Следователь находит улику спустя десять лет."
        self.assertEqual(story_sentences("Криминал", story + " Подпишись на бота в Телеграм."), [story])

    def test_caption_keeps_story_instead_of_title(self):
        caption = story_caption(" ".join("история" for _ in range(30)))
        self.assertEqual(len(caption.split()), 12)
        self.assertTrue(caption.endswith("…"))

    def test_overview_is_available_from_the_post_payload(self):
        post = SimpleNamespace(overview=" ", payload='{"overview":"Врачи спасают людей в отделении больницы."}')
        self.assertTrue(story_sentences("Больница Питт", post_overview(post)))


if __name__ == "__main__":
    unittest.main()
