"""Exercise the current vendor JSONL tool_call_id field without a provider."""

import json
import unittest

from aee.mcp_runtime.event_stream import EventParser


class HermesNativeStreamIDs(unittest.TestCase):
    def parse(self, start, end):
        events = [{'type': 'system', 'subtype': 'init'},
                  {'type': 'tool_use', 'name': 'read_file', **start},
                  {'type': 'tool_result', 'name': 'read_file', **end},
                  {'type': 'result', 'exit_code': 0, 'text': 'test nonce'}]
        parser = EventParser('hermes')
        parser.feed(('\n'.join(json.dumps(event) for event in events) + '\n').encode(), eof=True)
        return parser

    def test_current_vendor_pair(self):
        parser = self.parse({'tool_call_id': 'call-1'}, {'tool_call_id': 'call-1', 'is_error': False})
        self.assertIsNone(parser.error)
        self.assertEqual(parser.result(), 'test nonce')
        self.assertEqual(parser.tool_evidence()['tools_completed'], 1)

    def test_conflicting_absent_and_nonboolean_fields_fail_closed(self):
        for start, end in (
                ({'tool_call_id': 'call-1', 'tool_id': 'conflict'}, {'id': 'call-1', 'is_error': False}),
                ({'id': 'call-1'}, {'tool_call_id': 'call-1', 'id': 'conflict', 'is_error': False}),
                ({'tool_call_id': 'call-1'}, {'is_error': False}),
                ({'tool_call_id': 'call-1'}, {'tool_call_id': 'call-1', 'is_error': 'false'})):
            with self.subTest(start=start, end=end):
                parser = self.parse(start, end)
                self.assertEqual(parser.error.code, 'TOOL_EVIDENCE_INCOMPLETE')

    def test_real_error_is_not_a_successful_pair(self):
        parser = self.parse({'tool_call_id': 'call-1'}, {'tool_call_id': 'call-1', 'is_error': True})
        self.assertEqual(parser.error.code, 'REQUIRED_TOOL_FAILED')
