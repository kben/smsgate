import datetime
import logging
import os
import queue
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../server")))

import modem
import modempool
import sms
from gsmmodem.exceptions import CmsError


class FakeDiskQueue:
    def __init__(self):
        self.deleted = []

    def delete_outgoing_sms(self, sms_id):
        self.deleted.append(sms_id)

    def save_delivery_state(self, identifier, state):
        self.delivery_state = state


class FakeSent:
    def __init__(self, reference):
        self.reference = reference


class FakeGsm:
    """Stands in for the serial GsmModem: raises the given errors in order, then accepts."""

    def __init__(self, errors=None, reference=42):
        self.errors = list(errors or [])
        self.reference = reference
        self.calls = 0

    def sendSms(self, recipient, text, waitForDeliveryReport=False, sendFlash=False):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return FakeSent(self.reference)


def bare_modem(gsm=None):
    """A Modem object without starting its thread or touching serial ports."""
    m = modem.Modem.__new__(modem.Modem)
    m.identifier = "00"
    m.l = logging.getLogger("test-modem")
    m.sms_sender_queue = queue.Queue()
    m.sent_sms = {}
    m.retry_sms = []
    m.sent_by_reference = {}
    m.status_callback = None
    m.zustellung = {}
    m.sms_disk_queue = FakeDiskQueue()
    m.modem = gsm
    m.status = None
    return m


def new_sms(age_seconds=0):
    ts = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=age_seconds)
    return sms.SMS(sms_id=None, recipient="+491774812002", text="Login", timestamp=ts, sender="")


class TestRetryDecision(unittest.TestCase):

    def test_backoff_starts_at_5_doubles_and_caps_at_60(self):
        err = CmsError("AT+CMGS", 38)
        self.assertEqual(modem.retry_decision(0, err, None), (False, 5))
        self.assertEqual(modem.retry_decision(0, err, 5), (False, 10))
        self.assertEqual(modem.retry_decision(0, err, 40), (False, 60))
        self.assertEqual(modem.retry_decision(0, err, 60), (False, 60))

    def test_permanent_error_gives_up_at_once(self):
        self.assertTrue(modem.retry_decision(0, CmsError("AT+CMGS", 1), None)[0])

    def test_too_old_gives_up(self):
        self.assertTrue(modem.retry_decision(modem.MAX_SEND_AGE_SECONDS, CmsError("AT+CMGS", 38), 60)[0])


class TestDoSendSms(unittest.TestCase):

    def test_success_logs_reference_and_clears_disk_queue(self):
        m = bare_modem(FakeGsm(reference=7))
        s = new_sms()
        with self.assertLogs("test-modem", level="INFO") as logs:
            self.assertTrue(m._do_send_sms(s))
        self.assertIn(s.get_id(), m.sms_disk_queue.deleted)
        self.assertEqual(m.sent_by_reference[7][0], s.get_id())
        self.assertTrue(any("accepted by the network" in line and "reference 7" in line for line in logs.output))

    def test_error_schedules_retry_without_blocking(self):
        m = bare_modem(FakeGsm(errors=[CmsError("AT+CMGS", 38)]))
        s = new_sms()
        started = time.time()
        self.assertFalse(m._do_send_sms(s))
        self.assertLess(time.time() - started, 1, "the sending thread must not sleep for a retry")
        self.assertEqual(len(m.retry_sms), 1)
        self.assertEqual(s.retry_delay, modem.RETRY_DELAY_START)
        self.assertEqual(m.sms_disk_queue.deleted, [], "a retried SMS stays in the disk queue")

    def test_permanent_error_is_given_up(self):
        m = bare_modem(FakeGsm(errors=[CmsError("AT+CMGS", 1)]))
        s = new_sms()
        self.assertFalse(m._do_send_sms(s))
        self.assertEqual(m.retry_sms, [])
        self.assertIn(s.get_id(), m.sms_disk_queue.deleted)

    def test_due_retries_move_to_the_queue(self):
        m = bare_modem()
        s1, s2 = new_sms(), new_sms()
        m.retry_sms = [(time.time() - 1, s1), (time.time() + 30, s2)]
        wait = m._requeue_due_retries()
        self.assertIs(m.sms_sender_queue.get_nowait(), s1)
        self.assertEqual(m.retry_sms[0][1], s2)
        self.assertTrue(25 < wait <= 30)

    def test_wait_is_60_without_retries(self):
        self.assertEqual(bare_modem()._requeue_due_retries(), 60)


class TestDeliveryReport(unittest.TestCase):

    def test_report_is_logged_with_sms_id(self):
        m = bare_modem()
        s = new_sms()
        m._remember_reference(9, s)

        class Report:
            reference = 9
            number = "+491774812002"
            deliveryStatus = 0
            timeSent = datetime.datetime.now(datetime.timezone.utc)
            timeFinalized = datetime.datetime.now(datetime.timezone.utc)

        with self.assertLogs("test-modem", level="INFO") as logs:
            m._handle_status_report(Report())
        self.assertTrue(any(s.get_id() in line and "delivered" in line for line in logs.output))

    def test_status_texts(self):
        self.assertEqual(modem.delivery_status_text(0), "delivered")
        self.assertIn("keeps trying", modem.delivery_status_text(48))
        self.assertIn("failed", modem.delivery_status_text(68))


class TestMultipart(unittest.TestCase):

    def test_long_login_link_has_two_parts(self):
        link = "https://app.example.de/mitarbeiter/?token=" + "x" * 170
        self.assertEqual(modem.part_count("+491774812002", link), 2)
        self.assertEqual(modem.part_count("+491774812002", "Hallo"), 1)

    def test_part_references_count_back_and_wrap(self):
        self.assertEqual(modem.part_references(5, 2), [4, 5])
        self.assertEqual(modem.part_references(0, 2), [255, 0])
        self.assertEqual(modem.part_references(9, 1), [9])

    def test_both_parts_are_logged_with_sms_id(self):
        link = "https://app.example.de/mitarbeiter/?token=" + "x" * 170
        m = bare_modem(FakeGsm(reference=5))
        s = sms.SMS(sms_id=None, recipient="+491774812002", text=link, sender="")
        self.assertTrue(m._do_send_sms(s))

        class Report:
            number = "+491774812002"
            deliveryStatus = 0
            timeSent = None
            timeFinalized = None

        for ref, teil in ((4, "part 1/2"), (5, "part 2/2")):
            r = Report()
            r.reference = ref
            with self.assertLogs("test-modem", level="INFO") as logs:
                m._handle_status_report(r)
            self.assertTrue(any(s.get_id() in line and teil in line for line in logs.output), logs.output)


class TestHealthState(unittest.TestCase):

    def test_dead_sending_thread_is_critical(self):
        m = bare_modem()
        m.health_state, m.health_logs = "OK", None
        threading.Thread.__init__(m)
        m.run = lambda: None  # a thread that ends at once, like a crashed sending loop
        threading.Thread.start(m)
        m.join()
        self.assertEqual(m.get_health_state()[0], "CRITICAL")

    def test_not_started_thread_reports_stored_state(self):
        m = bare_modem()
        m.health_state, m.health_logs = "OK", None
        threading.Thread.__init__(m)
        self.assertEqual(m.get_health_state(), ("OK", None))


class TestUnroutable(unittest.TestCase):

    def pool(self):
        p = modempool.ModemPool(600)
        p.set_event_thread(threading.Event())
        p.disk_queue = FakeDiskQueue()
        return p

    def test_sms_without_modem_is_kept_and_retried(self):
        p = self.pool()
        s = new_sms()
        p.sms_queue_out.put(s)
        p.process_outgoing_sms()
        self.assertTrue(p.has_unroutable_sms())
        self.assertEqual(p.disk_queue.deleted, [])
        p.process_outgoing_sms()
        self.assertEqual(p.sms_unroutable, [s], "kept again, not duplicated")

    def test_old_sms_without_modem_is_given_up(self):
        p = self.pool()
        s = new_sms(age_seconds=modem.MAX_SEND_AGE_SECONDS + 1)
        p.sms_queue_out.put(s)
        p.process_outgoing_sms()
        self.assertFalse(p.has_unroutable_sms())
        self.assertIn(s.get_id(), p.disk_queue.deleted)


if __name__ == "__main__":
    unittest.main()


class FakePoolModem:
    """A pool member: health state and the SMS handed to it."""

    def __init__(self, state="OK"):
        self.state = state
        self.received = []

    def get_health_state(self):
        return self.state, None

    def send_sms(self, _sms):
        self.received.append(_sms)


def pool_with(**modems):
    p = modempool.ModemPool.__new__(modempool.ModemPool)
    p.modems = dict(modems)
    p.sent_sms = {}
    p.l = logging.getLogger("test-pool")

    class Router:
        def get(self, recipient):
            return None

    p.router = Router()
    return p


class TestFailover(unittest.TestCase):
    """02.12.2026: modem 01 had a weak signal (CMS 500 on every SMS) while modem 00 was fine."""

    def test_after_three_failures_the_sms_moves_to_a_healthy_modem(self):
        gesund = FakePoolModem()
        pool = pool_with(**{"00": gesund})
        m = bare_modem(FakeGsm(errors=[CmsError("AT+CMGS", 500)] * 3))
        m.identifier = "01"
        pool.modems["01"] = FakePoolModem()
        m.failover_callback = pool.hand_to_other_modem
        s = new_sms()
        for _ in range(modem.FAILOVER_AFTER_ATTEMPTS - 1):
            self.assertFalse(m._do_send_sms(s))
            self.assertEqual(gesund.received, [], "the first failures are retried on the same modem")
        m.retry_sms = []
        self.assertFalse(m._do_send_sms(s))
        self.assertEqual(gesund.received, [s])
        self.assertEqual(m.retry_sms, [], "a handed-over SMS is not retried on the old modem")
        self.assertEqual(pool.sent_sms[s.get_id()], "00")
        self.assertEqual(s.failed_attempts, 0)
        self.assertIsNone(s.retry_delay)

    def test_without_a_healthy_modem_the_sms_stays(self):
        pool = pool_with(**{"00": FakePoolModem(state="CRITICAL")})
        m = bare_modem(FakeGsm(errors=[CmsError("AT+CMGS", 500)] * 3))
        m.identifier = "01"
        m.failover_callback = pool.hand_to_other_modem
        s = new_sms()
        s.failed_attempts = modem.FAILOVER_AFTER_ATTEMPTS - 1
        self.assertFalse(m._do_send_sms(s))
        self.assertEqual(len(m.retry_sms), 1)

    def test_a_modem_already_tried_is_not_chosen_again(self):
        a = FakePoolModem()
        pool = pool_with(**{"00": a, "01": FakePoolModem()})
        s = new_sms()
        self.assertTrue(pool.hand_to_other_modem(s, "01"))
        self.assertFalse(pool.hand_to_other_modem(s, "00"), "both modems tried — stays at the last one")
        self.assertEqual(a.received, [s])

    def test_unhealthy_modem_hands_over_queue_and_retries(self):
        gesund = FakePoolModem()
        m = bare_modem()
        m.identifier = "01"
        pool = pool_with(**{"00": gesund})
        m.failover_callback = pool.hand_to_other_modem
        s1, s2 = new_sms(), new_sms()
        m.sms_sender_queue.put(s1)
        m.retry_sms = [(time.time() + 30, s2)]

        class Krank:
            def get_health_state(self):
                return "CRITICAL", None

            def hand_over_waiting(self):
                return m.hand_over_waiting()

        pool.modems["01"] = Krank()
        pool.hand_over_from_unhealthy_modems()
        self.assertEqual(gesund.received, [s1, s2])
        self.assertTrue(m.sms_sender_queue.empty())
        self.assertEqual(m.retry_sms, [])

    def test_timeouts_count_as_failed_attempts(self):
        """02.12.2026: every send on modem 01 ended in a timeout and the SMS went back to its own queue forever."""
        gesund = FakePoolModem()
        pool = pool_with(**{"00": gesund})
        m = bare_modem()
        m.identifier = "01"
        m.failover_callback = pool.hand_to_other_modem
        s = new_sms()
        for _ in range(modem.FAILOVER_AFTER_ATTEMPTS - 1):
            m._after_timeout(s)
            self.assertIs(m.sms_sender_queue.get_nowait(), s, "sent again by the same modem first")
        m._after_timeout(s)
        self.assertTrue(m.sms_sender_queue.empty())
        self.assertEqual(gesund.received, [s])


class TestTimeoutWithStatusReport(unittest.TestCase):
    """02.12.2026: modem 01 timed out on every send, yet each attempt produced a status report — the SMS went out
    and arrived up to four times."""

    class Owner:
        pass

    def report(self, number, sent_offset=0, status=0, reference=66):
        jetzt = datetime.datetime.now(datetime.timezone.utc)
        return modem.StatusReport(self.Owner(), 1, reference, number, jetzt + datetime.timedelta(seconds=sent_offset),
                                  jetzt + datetime.timedelta(seconds=sent_offset + 5), status)

    def test_indices_from_timeout_data(self):
        from gsmmodem.exceptions import TimeoutException
        self.assertEqual(modem.status_report_indices(TimeoutException(['+CDSI: "SR",66'])), [66])
        self.assertEqual(modem.status_report_indices(TimeoutException(None)), [])

    def test_same_number(self):
        self.assertTrue(modem.same_number("+491772445404", "01772445404"))
        self.assertFalse(modem.same_number("+491772445404", "+491772445405"))

    def test_report_of_the_attempt_marks_the_sms_sent(self):
        m = bare_modem()
        gemeldet = []
        m.status_callback = lambda sms_id, status, *rest: gemeldet.append(status)
        s = new_sms()
        bericht = self.report(s.get_recipient(), sent_offset=5)

        class Gsm:
            def readStoredSms(self, index, memory=None):
                return bericht

        m.modem = Gsm()
        m.pending_report_check = (s, time.time(), [66])
        m._check_pending_report()
        self.assertEqual(gemeldet, ["angenommen", "zugestellt"])
        self.assertTrue(m.sms_sender_queue.empty(), "not sent again")
        self.assertIn(s.get_id(), m.sms_disk_queue.deleted)

    def test_report_of_another_recipient_sends_again(self):
        m = bare_modem()
        s = new_sms()
        fremd = self.report("+4915100000000", sent_offset=5)

        class Gsm:
            def readStoredSms(self, index, memory=None):
                return fremd

        m.modem = Gsm()
        m.pending_report_check = (s, time.time(), [66])
        m._check_pending_report()
        self.assertIs(m.sms_sender_queue.get_nowait(), s)

    def test_old_report_of_the_same_recipient_sends_again(self):
        m = bare_modem()
        s = new_sms()
        alt = self.report(s.get_recipient(), sent_offset=-3600)

        class Gsm:
            def readStoredSms(self, index, memory=None):
                return alt

        m.modem = Gsm()
        m.pending_report_check = (s, time.time(), [66])
        m._check_pending_report()
        self.assertIs(m.sms_sender_queue.get_nowait(), s)


class TestUnreliableModem(unittest.TestCase):
    """02.12.2026: modem 01 timed out on nearly every SMS but reported OK after each reinitialization."""

    def test_two_timeouts_make_a_modem_unreliable_for_30_minutes(self):
        m = bare_modem()
        self.assertFalse(m.is_unreliable())
        m._note_send_timeout()
        self.assertFalse(m.is_unreliable())
        m._note_send_timeout()
        self.assertTrue(m.is_unreliable())
        m.send_timeouts = [time.time() - modem.UNZUVERLAESSIG_SECONDS - 1] * 2
        self.assertFalse(m.is_unreliable(), "old timeouts no longer count")

    def test_pool_prefers_a_reliable_modem(self):
        class Wackelig(FakePoolModem):
            def is_unreliable(self):
                return True

        gut, wackelig = FakePoolModem(), Wackelig()
        pool = pool_with(**{"00": gut, "01": wackelig})
        self.assertEqual(pool._reliable_alternative("01", "+491774812002"), "00")
        self.assertTrue(pool._is_unreliable("01"))
        self.assertIsNone(pool_with(**{"01": wackelig})._reliable_alternative("01", "+49"), "no other modem: stays")


class TestMultipartTimeout(unittest.TestCase):

    def test_matching_report_of_a_long_sms_is_not_sent_again(self):
        m = bare_modem()
        gemeldet = []
        m.status_callback = lambda sms_id, status, *rest: gemeldet.append(status)
        s = sms.SMS(sms_id=None, recipient="+491639215065", text="x" * 400,
                    timestamp=datetime.datetime.now(datetime.timezone.utc), sender="")
        bericht = TestTimeoutWithStatusReport().report("+491639215065", sent_offset=5)

        class Gsm:
            def readStoredSms(self, index, memory=None):
                return bericht

        m.modem = Gsm()
        m.pending_report_check = (s, time.time(), [69])
        m._check_pending_report()
        self.assertEqual(gemeldet, ["angenommen"], "only accepted — not every part is known to be delivered")
        self.assertTrue(m.sms_sender_queue.empty())
