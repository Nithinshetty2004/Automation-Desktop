import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

with mock.patch.dict(
    os.environ,
    {
        "PORTAL_USERNAME": "test-user",
        "PORTAL_PASSWORD": "test-password",
        "CHROME_PATH": "test-chrome",
    },
):
    from automation_engine.login import EXPECTED_N, _segment


class CaptchaSegmentationTests(unittest.TestCase):
    def test_splits_a_single_wide_segment_to_the_expected_count(self):
        image = np.full((40, 80), 255, dtype=np.uint8)
        cv2.rectangle(image, (10, 10), (60, 30), 0, thickness=-1)

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "captcha.png"
            self.assertTrue(cv2.imwrite(str(path), image))

            segments = _segment(path)

        self.assertEqual(len(segments), EXPECTED_N)


if __name__ == "__main__":
    unittest.main()
