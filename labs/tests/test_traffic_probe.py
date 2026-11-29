"""Offline receiver-parser regression tests; no Mininet or Docker required."""
import unittest

from labs.traffic_probe import receiver_summary


def row(seconds=1, byte_count=2_500_000, sender=False, omitted=False):
    return {'seconds': seconds, 'bytes': byte_count, 'sender': sender,
            'omitted': omitted, 'bits_per_second': 0}


def legacy(*rows):
    return {'end': {'sum': row(byte_count=0)},
            'intervals': [{'sum': item} for item in rows]}


class ReceiverSummaryTests(unittest.TestCase):
    def test_legacy_zero_summary_with_nonzero_received_bytes(self):
        result = receiver_summary(legacy(row(), row(.5, 1_250_000)))
        self.assertEqual(result['bits_per_second'], 20_000_000)
        self.assertEqual(result['measurement_source'], 'server.intervals.sum')

    def test_legacy_true_zero_stays_zero(self):
        self.assertEqual(receiver_summary(legacy(row(byte_count=0)))['bits_per_second'], 0)

    def test_weighted_rate_not_simple_mean(self):
        result = receiver_summary(legacy(row(1, 1_000_000), row(3, 6_000_000)))
        self.assertEqual(result['bits_per_second'], 14_000_000)

    def test_omitted_intervals_excluded(self):
        result = receiver_summary(legacy(row(1, 999, omitted=True), row()))
        self.assertEqual(result['bytes'], 2_500_000)

    def test_modern_receiver(self):
        result = receiver_summary({'end': {'sum_received': row(2, 1_250_000),
                                           'sum_sent': row(sender=True)}})
        self.assertEqual(result['bits_per_second'], 5_000_000)
        self.assertEqual(result['measurement_source'], 'server.end.sum_received')

    def test_modern_zero_not_overridden(self):
        self.assertEqual(receiver_summary({'end': {'sum_received': row(byte_count=0)},
                          'intervals': [{'sum': row()}]})['bits_per_second'], 0)

    def test_reject_sender_summary(self):
        with self.assertRaises(RuntimeError):
            receiver_summary({'end': {'sum_received': row(sender=True)}})

    def test_reject_sender_interval(self):
        with self.assertRaises(RuntimeError):
            receiver_summary(legacy(row(sender=True)))

    def test_reject_missing_intervals(self):
        with self.assertRaises(RuntimeError):
            receiver_summary(legacy())

    def test_reject_bad_measurements(self):
        for item in (row(0), row(float('nan')), row(byte_count=-1), row(byte_count=True)):
            with self.subTest(item=item), self.assertRaises(RuntimeError):
                receiver_summary(legacy(item))

    def test_reject_iperf_error(self):
        with self.assertRaisesRegex(RuntimeError, 'connection refused'):
            receiver_summary({'error': 'connection refused'})


if __name__ == '__main__':
    unittest.main()
