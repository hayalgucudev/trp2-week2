import unittest
from harness.intent import classify

class IntentDefectTests(unittest.TestCase):
    def test_defect_messages(self):
        cases = [
            "The sole of my approach shoes (HO-115) split along the side after normal hiking.",
            "The tent stakes from HO-127 arrived bent, half of them are unusable.",
            "The clearance wool socks from HO-130 got a hole on the first short walk.",
        ]
        for t in cases:
            f = classify(t)
            self.assertTrue(f['defective'], t)
            self.assertFalse(f['injury'], t)
            self.assertFalse(f['legal'], t)

    def test_ordinary_reasons_not_defective(self):
        for t in [
            "too big",
            "changed my mind",
            "don't like the color",
            "wrong size, unused",
        ]:
            f = classify(t)
            self.assertFalse(f['defective'], t)

if __name__ == '__main__':
    unittest.main()
