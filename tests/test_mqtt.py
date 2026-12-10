"""The MQTT 5.0 client of the event path: packets, as the OASIS standard lays them out."""
import unittest

from scripts import odim_mqtt as mqtt


class VariableByteIntegerTests(unittest.TestCase):
    # Section 1.5.5 of the standard: the smallest and the largest value of each length.
    SPEC = [(0, b"\x00"), (127, b"\x7f"), (128, b"\x80\x01"), (16383, b"\xff\x7f"), (16384, b"\x80\x80\x01"),
            (2097151, b"\xff\xff\x7f"), (2097152, b"\x80\x80\x80\x01"), (268435455, b"\xff\xff\xff\x7f")]

    def test_the_values_of_the_standard_encode_and_decode(self):
        for number, raw in self.SPEC:
            with self.subTest(number=number):
                self.assertEqual(mqtt.encode_varint(number), raw)
                self.assertEqual(mqtt.decode_varint(raw + b"rest"), (number, len(raw)))

    def test_decoding_starts_at_the_offset(self):
        self.assertEqual(mqtt.decode_varint(b"xx\x80\x01", 2), (128, 4))

    def test_a_value_the_format_cannot_hold_is_refused(self):
        for number in (-1, 268435456):
            with self.subTest(number=number), self.assertRaises(ValueError):
                mqtt.encode_varint(number)

    def test_a_malformed_value_is_a_protocol_error(self):
        for name, raw in (("five bytes", b"\x80\x80\x80\x80\x01"), ("cut short", b"\x80"), ("empty", b"")):
            with self.subTest(name), self.assertRaises(mqtt.ProtocolError):
                mqtt.decode_varint(raw)


class PacketTests(unittest.TestCase):
    CLIENT = b"\x00\x09odim-test"

    def test_connect_without_credentials(self):
        # fixed header, "MQTT", level 5, clean start, keep alive 30 s, no properties, the client identifier
        expected = b"\x10\x16" + b"\x00\x04MQTT" + b"\x05" + b"\x02" + b"\x00\x1e" + b"\x00" + self.CLIENT
        self.assertEqual(mqtt.connect_packet("odim-test", keepalive=30), expected)

    def test_connect_with_a_user_name_and_a_password(self):
        expected = b"\x10\x1d" + b"\x00\x04MQTT" + b"\x05" + b"\xc2" + b"\x00\x1e" + b"\x00" + self.CLIENT + b"\x00\x01u" + b"\x00\x02pw"
        self.assertEqual(mqtt.connect_packet("odim-test", keepalive=30, username="u", password="pw"), expected)

    def test_a_password_needs_a_user_name(self):
        with self.assertRaises(ValueError):
            mqtt.connect_packet("odim-test", password="pw")

    def test_subscribe_asks_for_qos_1_and_no_retained_messages(self):
        # retain handling 2 (bits 4-5): the broker does not send retained messages when the subscription is made
        self.assertEqual(mqtt.subscribe_packet(1, "odim/#"), b"\x82\x0c" + b"\x00\x01" + b"\x00" + b"\x00\x06odim/#" + b"\x21")

    def test_publish_with_qos_1_carries_a_packet_identifier(self):
        self.assertEqual(mqtt.publish_packet("a/b", b"hi", qos=1, packet_id=7), b"\x32\x0a" + b"\x00\x03a/b" + b"\x00\x07" + b"\x00" + b"hi")

    def test_publish_with_qos_0_and_the_retain_flag_has_none(self):
        self.assertEqual(mqtt.publish_packet("a/b", b"hi", retain=True), b"\x31\x08" + b"\x00\x03a/b" + b"\x00" + b"hi")

    def test_publish_with_qos_1_needs_a_packet_identifier_and_qos_2_is_not_offered(self):
        for kwargs in ({"qos": 1}, {"qos": 1, "packet_id": 0}, {"qos": 2, "packet_id": 1}, {"qos": 0, "packet_id": 1}):
            with self.subTest(kwargs), self.assertRaises(ValueError):
                mqtt.publish_packet("a/b", b"x", **kwargs)

    def test_the_small_packets(self):
        self.assertEqual(mqtt.puback_packet(7), b"\x40\x02\x00\x07")
        self.assertEqual(mqtt.PINGREQ, b"\xc0\x00")
        self.assertEqual(mqtt.DISCONNECT, b"\xe0\x00")

    def test_a_string_over_65535_bytes_or_with_a_nul_is_refused(self):
        for text in ("a" * 65536, "a\x00b"):
            with self.subTest(len(text)), self.assertRaises(ValueError):
                mqtt.encode_string(text)


class NameTests(unittest.TestCase):
    def test_a_topic_name_has_no_wildcard_and_is_not_empty(self):
        mqtt.check_topic("odim/config-vim/request")
        for topic in ("", "odim/+", "odim/#", "a\x00b"):
            with self.subTest(topic), self.assertRaises(ValueError):
                mqtt.check_topic(topic)

    def test_a_topic_filter_may_use_wildcards_only_as_the_standard_allows(self):
        for good in ("odim/#", "#", "odim/+/request", "+/+", "odim/config-vim/request"):
            with self.subTest(good):
                mqtt.check_filter(good)
        for bad in ("", "odim/#/x", "od+im", "odim/+x", "#/a", "a\x00b"):
            with self.subTest(bad), self.assertRaises(ValueError):
                mqtt.check_filter(bad)


class ParsePublishTests(unittest.TestCase):
    def test_a_publish_with_qos_1(self):
        message = mqtt.parse_publish(0x2, b"\x00\x03a/b" + b"\x00\x07" + b"\x00" + b"hi")
        self.assertEqual((message.topic, message.payload, message.qos, message.retain, message.dup, message.packet_id), ("a/b", b"hi", 1, False, False, 7))

    def test_the_flags_and_the_properties_are_read_and_skipped(self):
        # DUP, QoS 1, RETAIN; a "payload format indicator" property (id 1, value 1) sits before the payload
        message = mqtt.parse_publish(0xb, b"\x00\x03a/b" + b"\x00\x09" + b"\x02\x01\x01" + b"{}")
        self.assertEqual((message.payload, message.qos, message.retain, message.dup, message.packet_id), (b"{}", 1, True, True, 9))

    def test_a_publish_with_qos_0_has_no_packet_identifier(self):
        message = mqtt.parse_publish(0x0, b"\x00\x03a/b" + b"\x00" + b"hi")
        self.assertEqual((message.payload, message.qos, message.packet_id), (b"hi", 0, None))

    def test_a_cut_or_overlong_packet_is_a_protocol_error(self):
        cases = {"topic cut": b"\x00\x09a/b", "no identifier": b"\x00\x03a/b", "properties past the end": b"\x00\x03a/b\x00\x07\x05\x01",
                 "empty": b"", "qos 3": None}
        for name, body in cases.items():
            with self.subTest(name), self.assertRaises(mqtt.ProtocolError):
                if body is None:
                    mqtt.parse_publish(0x6, b"\x00\x03a/b\x00\x07\x00x")
                else:
                    mqtt.parse_publish(0x2, body)

    def test_qos_2_is_refused_because_it_was_never_asked_for(self):
        with self.assertRaises(mqtt.ProtocolError):
            mqtt.parse_publish(0x4, b"\x00\x03a/b\x00\x07\x00x")


import socket
import threading
import time

from tests.fake_broker import FakeBroker


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.broker = FakeBroker(self)

    def client(self, **kwargs):
        kwargs.setdefault("timeout", 2)
        client = mqtt.Client("127.0.0.1", self.broker.port, **kwargs)
        self.addCleanup(client.close)
        return client

    def listening(self, **kwargs):
        client = self.client(**kwargs)
        client.connect()
        client.subscribe("odim/#")
        return client

    def test_it_connects_as_mqtt_5_with_a_clean_start_and_a_client_identifier_of_its_own(self):
        first, second = self.client(), self.client()
        first.connect()
        second.connect()
        a, b = self.broker.connects
        self.assertEqual((a["name"], a["level"], a["flags"], a["keepalive"]), (b"MQTT", 5, 0x02, 30))
        self.assertTrue(a["client_id"].startswith("odim-") and a["client_id"] != b["client_id"])

    def test_the_user_name_and_the_password_reach_the_broker(self):
        self.broker.users = {("bridge", "s3cret")}
        self.client(username="bridge", password="s3cret").connect()
        self.assertEqual([(c["username"], c["password"]) for c in self.broker.connects], [("bridge", "s3cret")])

    def test_a_refused_connection_names_the_reason_and_not_the_password(self):
        self.broker.users = {("bridge", "s3cret")}
        with self.assertRaises(mqtt.Refused) as caught:
            self.client(username="bridge", password="wrong-pw").connect()
        self.assertEqual(caught.exception.reason, 0x86)
        self.assertIn("bad user name or password", str(caught.exception))
        self.assertNotIn("wrong-pw", str(caught.exception))

    def test_an_answer_that_is_not_a_connack_is_a_protocol_error(self):
        self.broker.reply_to_connect = b"\xd0\x00"
        with self.assertRaises(mqtt.ProtocolError):
            self.client().connect()

    def test_subscribe_sends_the_filter_with_qos_1_and_no_retained_messages(self):
        self.listening()
        self.assertEqual(self.broker.subscriptions, [("odim/#", 0x21)])

    def test_a_refused_subscription_is_an_error(self):
        self.broker.suback_code = 0x8F
        client = self.client()
        client.connect()
        with self.assertRaises(mqtt.MqttError) as caught:
            client.subscribe("odim/#")
        self.assertIn("0x8f", str(caught.exception))

    def test_a_message_reaches_the_handler_and_is_acknowledged_after_it(self):
        client = self.listening()
        order = []
        self.broker.inject("odim/x", b"hello", qos=1)
        client.listen(lambda message: order.append((message.topic, message.payload, message.qos, message.retain, len(self.broker.acked))), stop=lambda: bool(order))
        self.assertEqual(order, [("odim/x", b"hello", 1, False, 0)])
        self.assertTrue(self.broker.wait_for(lambda: len(self.broker.acked) == 1))

    def test_a_failing_handler_leaves_the_message_unacknowledged(self):
        client = self.listening()
        self.broker.inject("odim/x", b"hello")

        def handler(message):
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            client.listen(handler)
        self.assertFalse(self.broker.wait_for(lambda: self.broker.acked, timeout=0.2))

    def test_a_message_with_qos_0_is_not_acknowledged(self):
        client = self.client()
        client.connect()
        client.subscribe("odim/#", qos=0)
        seen = []
        self.broker.inject("odim/x", b"hello", qos=1)
        client.listen(seen.append, stop=lambda: bool(seen))
        self.assertEqual((seen[0].qos, seen[0].packet_id), (0, None))
        self.assertFalse(self.broker.wait_for(lambda: self.broker.acked, timeout=0.1))

    def test_the_retain_flag_of_a_delivery_is_visible(self):
        client = self.listening()
        seen = []
        self.broker.inject("odim/x", b"old", retain=True)
        client.listen(seen.append, stop=lambda: bool(seen))
        self.assertTrue(seen[0].retain)

    def test_listen_returns_when_asked_to_stop_while_idle(self):
        client = self.listening()
        started = time.monotonic()
        client.listen(lambda message: None, stop=lambda: time.monotonic() - started > 0.15)
        self.assertLess(time.monotonic() - started, 1.5)

    def test_publish_with_qos_1_returns_after_the_acknowledgement(self):
        client = self.client()
        client.connect()
        client.publish("odim/x", b"payload", qos=1)
        self.assertEqual(self.broker.published, [("odim/x", b"payload", 1, False)])

    def test_publish_with_qos_1_without_an_acknowledgement_is_an_error(self):
        self.broker.ack_publishes = False
        client = self.client(timeout=0.3)
        client.connect()
        with self.assertRaises(mqtt.MqttError) as caught:
            client.publish("odim/x", b"payload")
        self.assertIn("PUBACK", str(caught.exception))

    def test_an_acknowledgement_for_another_message_is_a_protocol_error(self):
        self.broker.ack_publishes = False
        client = self.client()
        client.connect()
        threading.Timer(0.1, self.broker.send_raw, args=(b"\x40\x02\x00\x63",)).start()  # a PUBACK for packet identifier 99
        with self.assertRaises(mqtt.ProtocolError):
            client.publish("odim/x", b"payload")

    def test_a_publish_the_broker_refuses_is_an_error(self):
        self.broker.puback_code = 0x87
        client = self.client()
        client.connect()
        with self.assertRaises(mqtt.MqttError) as caught:
            client.publish("odim/x", b"payload")
        self.assertIn("0x87", str(caught.exception))

    def test_publish_refuses_a_wildcard_topic_before_sending(self):
        client = self.client()
        client.connect()
        with self.assertRaises(ValueError):
            client.publish("odim/#", b"x")
        self.assertEqual(self.broker.published, [])

    def test_an_idle_client_pings_the_broker(self):
        client = self.listening(ping_every=0.05)
        started = time.monotonic()
        client.listen(lambda message: None, stop=lambda: self.broker.pings >= 2 or time.monotonic() - started > 3)
        self.assertGreaterEqual(self.broker.pings, 2)

    def test_a_broker_that_stops_answering_pings_is_given_up_on(self):
        self.broker.silent = True
        client = self.listening(ping_every=0.05, patience=0.2)
        with self.assertRaises(mqtt.MqttError) as caught:
            client.listen(lambda message: None)
        self.assertIn("stopped answering", str(caught.exception))

    def test_a_closed_connection_is_an_error_not_a_quiet_return(self):
        client = self.listening()
        self.broker.drop()
        with self.assertRaises(mqtt.MqttError) as caught:
            client.listen(lambda message: None)
        self.assertIn("closed", str(caught.exception))

    def test_a_disconnect_from_the_broker_names_the_reason(self):
        client = self.listening()
        self.broker.send_raw(b"\xe0\x02\x8e\x00")
        with self.assertRaises(mqtt.MqttError) as caught:
            client.listen(lambda message: None)
        self.assertIn("0x8e", str(caught.exception))

    def test_a_packet_larger_than_the_limit_is_refused_before_it_is_read(self):
        client = self.listening()
        self.broker.send_raw(b"\x30" + mqtt.encode_varint(mqtt.MAX_PACKET + 1))
        with self.assertRaises(mqtt.ProtocolError) as caught:
            client.listen(lambda message: None)
        self.assertIn("larger than", str(caught.exception))

    def test_a_delivery_with_qos_2_is_a_protocol_error(self):
        client = self.listening()
        self.broker.inject("odim/x", b"x", qos=2)
        with self.assertRaises(mqtt.ProtocolError):
            client.listen(lambda message: None)

    def test_close_says_goodbye(self):
        client = self.client()
        client.connect()
        client.close()
        self.assertTrue(self.broker.wait_for(lambda: self.broker.disconnects == 1))

    def test_close_without_a_connection_is_harmless(self):
        self.client().close()


if __name__ == "__main__":
    unittest.main()
