import unittest

from taskonaut.artifacts import image_content_matches


class ImageContentTests(unittest.TestCase):
    def test_a_text_file_relabelled_as_an_image_is_refused(self):
        for media_type in ("image/png", "image/jpeg", "image/gif", "image/webp", "image/svg+xml"):
            self.assertFalse(image_content_matches(media_type, b"plain text"), media_type)

    def test_non_image_media_types_are_not_inspected(self):
        self.assertTrue(image_content_matches("text/plain", b"plain text"))
        self.assertTrue(image_content_matches("application/octet-stream", b"\x00\x01"))

    def test_declared_image_signatures_are_accepted(self):
        png = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 21
        jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 16
        gif = b"GIF89a" + b"\x00" * 16
        webp = b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"\x00" * 8
        self.assertTrue(image_content_matches("image/png", png))
        self.assertTrue(image_content_matches("image/jpeg", jpeg))
        self.assertTrue(image_content_matches("image/gif", gif))
        self.assertTrue(image_content_matches("image/webp", webp))
        self.assertFalse(image_content_matches("image/png", png[:20]))


if __name__ == "__main__":
    unittest.main()
