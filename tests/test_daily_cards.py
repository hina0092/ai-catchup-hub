from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from collector.card_trial import ROOT, Rejected, exclusive_json
from collector.daily_cards import (checked_feed, configuration, empty_feed, generate,
                                   candidates, daily_provider, DAILY_PROMPT)
from collector.article_source import article_text
from tests.test_card_trial import ENV, NOW, result

# Existing regressions retain the legacy batch size and one candidate slot.
CONFIG = {**json.loads((ROOT / 'collector/daily_config.json').read_text(encoding='utf-8')),
          'requests_per_run': 3, 'generation_candidate_slots': 1}
EXCERPT = 'これは入力から抽出された記事本文のテストです。' * 40


def row(index=0, host='zenn.dev', source='Zenn AI', **extra):
    return dict(title='AIのしくみを試した記録', url=f'https://{host}/articles/daily-{index}',
                source=source, published_at=(NOW - timedelta(hours=index)).isoformat(), **extra)


def provider(model, key, article):
    return result({**article, 'article_kind': 'practice' if article['article_kind'] == 'auto' else article['article_kind']})


class DailyCardsTests(TestCase):
    def test_hundred_cards_survive_loading_and_new_addition_replaces_oldest(self):
        self.assertEqual(CONFIG['retained_cards'], 100)
        feed = self.generate(rows=[row(0)])
        template = feed['entries'][0]
        feed['entries'] = []
        for index in range(100):
            entry = deepcopy(template)
            entry.update(id=f'a{index:020x}', url=f'https://zenn.dev/articles/retained-{index}',
                         published_on=(NOW - timedelta(days=index + 1)).date().isoformat())
            feed['entries'].append(entry)
        checked_feed(feed)
        oldest = feed['entries'][-1]['id']
        oversized = deepcopy(feed)
        extra = deepcopy(template)
        oversized['entries'].append(extra)
        with self.assertRaises(ValueError):
            checked_feed(oversized)
        for limit in (4, 101, True, '100'):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                configuration({**CONFIG, 'retained_cards': limit})
        send = Mock(side_effect=provider)
        updated = self.generate(rows=[row(1)], feed=feed, provider=send, now=NOW + timedelta(days=1))
        checked_feed(updated)
        self.assertEqual(len(updated['entries']), 100)
        self.assertNotIn(oldest, {entry['id'] for entry in updated['entries']})
        self.assertEqual(updated['entries'][0]['url'], row(1)['url'])
        self.assertEqual(send.call_count, 1)

    def test_two_candidate_slots_keep_stable_third_after_rejections_and_restart(self):
        config = json.loads((ROOT / 'collector/daily_config.json').read_text(encoding='utf-8'))
        self.assertEqual(config['generation_candidate_slots'], 2)
        requested, variants = [], []
        def send(model, key, article):
            requested.append(article['id'])
            variants.append(article['_generation_variant'])
            card = provider(model, key, article)
            if article['_generation_variant'] == 'short_diagram_v1':
                card['diagram']['nodes'][1] = 'あ' * 36
            return card
        with self.assertLogs('collector.daily_cards', level='INFO') as logs:
            first = self.generate(config=config, provider=send)
            feed = self.generate(config=config, provider=send, feed=first)
        self.assertEqual((first['status'], len(first['entries'])), ('invalid_outputs', 0))
        self.assertEqual(variants, ['short_diagram_v1', 'short_diagram_v1', 'stable'])
        self.assertEqual(len(set(requested)), 3)
        self.assertEqual((len(feed['entries']), feed['addition_stats']['count']), (1, 1))
        rejected = [json.loads(r.getMessage()) for r in logs.records
                    if json.loads(r.getMessage())['event'] == 'daily_card_rejected']
        self.assertEqual([(r['field'], r['detail']) for r in rejected],
                         [('diagram.nodes.1', 'too_long')] * 2)
        self.generate(config=config, provider=send, feed=feed)
        self.assertEqual(len(requested), 3)
        next_day = NOW + timedelta(days=1)
        self.generate(config=config, provider=send, feed=feed, now=next_day)
        self.generate(config=config, provider=send, feed=feed, now=next_day)
        self.assertEqual(variants[3:], ['short_diagram_v1', 'short_diagram_v1', 'stable'])

    def test_two_candidate_slots_count_manual_reservations_and_support_rollback(self):
        config = json.loads((ROOT / 'collector/daily_config.json').read_text(encoding='utf-8'))
        exclusive_json(self.ledger / f'{NOW.date().isoformat()}-manual-abcdef123456.json', {})
        variants = []
        def send(model, key, article):
            variants.append(article['_generation_variant'])
            return provider(model, key, article)
        self.generate(config=config, provider=send)
        self.assertEqual(variants, ['short_diagram_v1', 'stable'])
        disabled = {**config, 'generation_candidate': 'off'}
        for _ in range(2):
            self.generate(config=disabled, provider=send, now=NOW + timedelta(days=1))
        self.assertEqual(variants[2:], ['stable'] * 3)
        for slots in (1, None):
            legacy = {**config, 'generation_candidate_slots': slots}
            if slots is None:
                del legacy['generation_candidate_slots']
            day = NOW + timedelta(days=2 if slots == 1 else 3)
            for _ in range(2):
                self.generate(config=legacy, provider=send, now=day)
            self.assertEqual(variants[-3:], ['short_diagram_v1', 'stable', 'stable'])
        for slots in (0, -1, 3, True, '2', None):
            with self.subTest(slots=slots), self.assertRaises(ValueError):
                configuration({**config, 'generation_candidate_slots': slots})

    def test_production_splits_requests_and_legacy_config_without_limit_still_batches(self):
        config = json.loads((ROOT / 'collector/daily_config.json').read_text(encoding='utf-8'))
        self.assertEqual((config['daily_requests'], config['requests_per_run']), (3, 2))
        send = Mock(side_effect=provider)
        feed = self.generate(config=config, provider=send)
        self.assertEqual((send.call_count, len(feed['entries'])), (2, 2))
        feed = self.generate(config=config, provider=send, feed=feed)
        self.assertEqual((send.call_count, len(feed['entries'])), (3, 3))
        self.generate(config=config, provider=send, feed=feed)
        self.assertEqual(send.call_count, 3)
        legacy = {key: value for key, value in CONFIG.items() if key != 'requests_per_run'}
        self.generate(config=legacy, provider=send, rows=[row(i) for i in range(10, 15)],
                      now=NOW + timedelta(days=1))
        self.assertEqual(send.call_count, 6)
        for value in (0, -1, 4, True, '1', None):
            with self.subTest(limit=value), self.assertRaises(ValueError):
                configuration({**CONFIG, 'requests_per_run': value})

    def test_two_observed_starts_use_three_slots_after_long_diagram_or_first_503(self):
        config = json.loads((ROOT / 'collector/daily_config.json').read_text(encoding='utf-8'))
        for scenario, expected_runs in (('long_diagram', [2, 1]), ('first_503', [1, 2])):
            with self.subTest(scenario=scenario), TemporaryDirectory() as directory:
                requested, variants = [], []
                def send(model, key, article):
                    requested.append(article['id'])
                    variants.append(article['_generation_variant'])
                    if scenario == 'first_503' and len(requested) == 1:
                        raise HTTPError('https://example.com', 503, 'PRIVATE_KEY', {}, None)
                    card = provider(model, key, article)
                    if scenario == 'long_diagram' and len(requested) == 2:
                        card['diagram']['nodes'][1] = 'あ' * 36
                    return card
                feed, per_run = empty_feed(), []
                with self.assertLogs('collector.daily_cards', level='INFO') as logs:
                    for _ in range(2):
                        before = len(requested)
                        feed = self.generate(config=config, ledger=Path(directory), provider=send, feed=feed)
                        per_run.append(len(requested) - before)
                    blocked = self.generate(config=config, ledger=Path(directory), provider=send, feed=feed)
                self.assertEqual(per_run, expected_runs)
                self.assertEqual(len(set(requested)), 3)
                self.assertEqual(variants, ['short_diagram_v1', 'short_diagram_v1', 'stable'])
                self.assertEqual(len(feed['entries']), 2)
                self.assertEqual(feed['addition_stats']['count'], 2)
                self.assertEqual(blocked['status'], 'budget_limit')
                self.assertEqual(blocked['entries'], feed['entries'])
                self.assertEqual(len(list(Path(directory).glob('*.json'))), 3)
                self.assertNotIn('PRIVATE_KEY', str(logs.output))

    def test_two_per_run_respects_manual_reservations_and_daily_429_stop(self):
        config = json.loads((ROOT / 'collector/daily_config.json').read_text(encoding='utf-8'))
        exclusive_json(self.ledger / f'{NOW.date().isoformat()}-manual-abcdef123456.json', {})
        send = Mock(side_effect=provider)
        feed = self.generate(config=config, provider=send)
        self.assertEqual((send.call_count, len(feed['entries'])), (2, 2))
        self.generate(config=config, provider=send, feed=feed)
        self.assertEqual(send.call_count, 2)
        tomorrow = NOW + timedelta(days=1)
        failed = self.generate(config=config, now=tomorrow,
            provider=Mock(side_effect=HTTPError('https://example.com', 429, 'PRIVATE_KEY', {}, None)))
        self.assertEqual(failed['status'], 'rate_limit')
        forbidden = Mock(side_effect=AssertionError('no further calls after 429'))
        self.generate(config=config, now=tomorrow, provider=forbidden)
        forbidden.assert_not_called()

    def test_split_runs_reproduce_language_rejection_and_503_without_resending(self):
        config = {**CONFIG, 'requests_per_run': 1}
        requested = []
        variants = []
        def send(model, key, article):
            requested.append(article['id'])
            variants.append(article['_generation_variant'])
            if len(requested) == 3:
                raise HTTPError('https://private.invalid', 503, 'PRIVATE_KEY', {}, None)
            card = provider(model, key, article)
            if len(requested) == 2:
                card['diagram']['nodes'][0] = 'PRIVATE_ENGLISH_ONLY'
            return card
        with self.assertLogs('collector.daily_cards', level='INFO') as logs:
            first = self.generate(config=config, provider=send)
            second = self.generate(config=config, provider=send, feed=first, now=NOW + timedelta(hours=1))
            third = self.generate(config=config, provider=send, feed=second, now=NOW + timedelta(hours=2))
            blocked = self.generate(config=config, provider=send, feed=third, now=NOW + timedelta(hours=3))
        self.assertEqual(len(set(requested)), 3)
        self.assertEqual(variants, ['short_diagram_v1', 'stable', 'stable'])
        self.assertEqual(second['status'], 'invalid_outputs')
        self.assertEqual(third['status'], 'provider_error')
        self.assertEqual(blocked['status'], 'budget_limit')
        self.assertEqual(third['entries'], first['entries'])
        self.assertEqual(third['updated_at'], first['updated_at'])
        self.assertEqual(third['addition_stats']['count'], 1)
        self.assertEqual(len(list(self.ledger.glob('*.json'))), 3)
        events = [json.loads(record.getMessage()) for record in logs.records]
        self.assertTrue(any(e.get('field') == 'diagram.nodes.0' and e.get('reason') == 'invalid_language' for e in events))
        self.assertTrue(any(e.get('http_status') == 503 for e in events))
        self.assertNotIn('PRIVATE_KEY', str(logs.output))

    def test_first_503_leaves_remaining_slots_for_later_runs_and_then_resets_next_day(self):
        config = {**CONFIG, 'requests_per_run': 1}
        first = self.generate(config=config, provider=Mock(side_effect=HTTPError('https://example.com', 503, '', {}, None)))
        send = Mock(side_effect=provider)
        second = self.generate(config=config, provider=send, feed=first)
        third = self.generate(config=config, provider=send, feed=second)
        self.generate(config=config, provider=send, feed=third)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(len(third['entries']), 2)
        self.assertEqual(third['addition_stats']['count'], 2)
        self.assertEqual(len(list(self.ledger.glob('*.json'))), 3)
        tomorrow = self.generate(config=config, provider=send, feed=third, now=NOW + timedelta(days=1))
        self.assertEqual(send.call_count, 3)
        self.assertEqual(tomorrow['addition_stats']['count'], 1)
        self.assertEqual(len(list(self.ledger.glob('*.json'))), 4)

    def test_split_runs_share_manual_budget_and_429_blocks_following_slots(self):
        exclusive_json(self.ledger / f'{NOW.date().isoformat()}-manual-abcdef123456.json', {})
        config = {**CONFIG, 'requests_per_run': 1}
        send = Mock(side_effect=provider)
        first = self.generate(config=config, provider=send)
        second = self.generate(config=config, provider=send, feed=first)
        self.generate(config=config, provider=send, feed=second)
        self.assertEqual(send.call_count, 2)
        tomorrow = NOW + timedelta(days=1)
        failed = self.generate(config=config, now=tomorrow, provider=Mock(side_effect=HTTPError('https://example.com', 429, '', {}, None)))
        self.assertEqual(failed['status'], 'rate_limit')
        forbidden = Mock(side_effect=AssertionError('429 must stop the entire day'))
        self.generate(config=config, now=tomorrow, provider=forbidden)
        forbidden.assert_not_called()

    def test_addition_stats_accumulate_same_day_and_ignore_failed_attempts(self):
        first = self.generate(rows=[row(0)])
        self.assertEqual(first['addition_stats'], dict(day=NOW.date().isoformat(), count=1, complete=True))
        second = self.generate(rows=[row(1)], feed=first)
        self.assertEqual(second['addition_stats']['count'], 2)
        with self.assertLogs('collector.daily_cards', level='WARNING'):
            failed = self.generate(rows=[row(2)], feed=second, provider=Mock(side_effect=Rejected('invalid_text')))
        self.assertEqual(failed['addition_stats']['count'], 2)
        self.assertEqual(failed['entries'], second['entries'])
        self.assertEqual(self.generate(feed=failed)['addition_stats']['count'], 2)
        self.assertEqual(first['addition_stats']['count'], 1)

    def test_addition_stats_count_only_retained_additions_and_roll_over_by_jst_day(self):
        first = self.generate(rows=[row(0), row(1), row(2)])
        tomorrow = NOW + timedelta(days=1)
        second = self.generate(rows=[row(24), row(25), row(26)], feed=first,
                               config={**CONFIG, 'retained_cards': 5}, now=tomorrow)
        self.assertEqual(len(second['entries']), 5)
        self.assertEqual(second['addition_stats'], dict(day=tomorrow.date().isoformat(), count=2, complete=True))
        no_new = self.generate(rows=[], feed=second, now=NOW + timedelta(days=2))
        self.assertEqual(no_new['addition_stats']['count'], 0)
        self.assertTrue(no_new['addition_stats']['complete'])
        self.assertEqual(no_new['updated_at'], second['updated_at'])

    def test_legacy_addition_counts_are_lower_bounds_and_invalid_stats_are_rejected(self):
        old = self.generate(rows=[row(0), row(1), row(2)])
        del old['addition_stats']
        checked_feed(old)
        migrated = self.generate(rows=[], feed=old)
        self.assertEqual(migrated['addition_stats'], dict(day=NOW.date().isoformat(), count=3, complete=False))
        for change in ({'count': True}, {'count': -1}, {'complete': 1}, {'day': '2026-02-31'}):
            bad = deepcopy(migrated)
            bad['addition_stats'].update(change)
            with self.assertRaises(ValueError):
                checked_feed(bad)

    def test_repeated_cast_is_rejected_without_losing_previous_card(self):
        first = self.generate(rows=[row(0)])
        def repeated(model, key, article):
            card = provider(model, key, article)
            for comment, old in zip(card['comments'], first['entries'][0]['card']['comments']):
                comment['name'] = old['name']
            return card
        with self.assertLogs('collector.daily_cards', level='WARNING') as logs:
            second = self.generate(rows=[row(1)], feed=first, provider=repeated)
        self.assertEqual(second['entries'], first['entries'])
        self.assertEqual(second['updated_at'], first['updated_at'])
        self.assertEqual(second['status'], 'invalid_outputs')
        self.assertTrue(any(code in logs.output[0] for code in ('comment_cast_repeated', 'comment_speaker')))
        self.assertNotIn('previous_commenters', json.dumps(second))

    def test_previous_cast_is_passed_to_next_request_and_changes_in_same_run(self):
        received = []
        def send(model, key, article):
            received.append(article.get('previous_commenters', []))
            return provider(model, key, article)
        feed = self.generate(provider=send)
        self.assertEqual(len(feed['entries']), 3)
        self.assertEqual(received[0], [])
        self.assertEqual(len(received[1]), 4)
        self.assertNotEqual(set(received[1]), set(received[2]))
        self.assertNotIn('previous_commenters', json.dumps(feed))

    def setUp(self):
        self.temp = TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.ledger = Path(self.temp.name)

    def generate(self, rows=None, feed=None, **changes):
        args = dict(rows=rows if rows is not None else [row(i) for i in range(5)],
                    feed=feed or empty_feed(), ledger=self.ledger, config=CONFIG, env=ENV,
                    persist=Mock(), now=NOW, provider=provider,
                    reader=Mock(return_value=EXCERPT), sleep=Mock())
        args.update(changes)
        return generate(**args)

    def test_three_requests_reserved_before_calls_and_not_repeated(self):
        durable = []
        def persist(ledger):
            durable[:] = list(ledger.glob('2026-10-24-*.json'))
        def send(*args):
            self.assertGreater(len(durable), send.calls)
            send.calls += 1
            return provider(*args)
        send.calls = 0
        feed = self.generate(persist=persist, provider=send)
        self.assertEqual(len(feed['entries']), 3)
        self.assertEqual(send.calls, 3)
        self.assertEqual(self.generate(feed=feed, provider=send)['status'], 'budget_limit')
        self.assertEqual(send.calls, 3)
        self.assertNotIn('source_text', json.dumps(feed))
        self.assertNotIn('grounding', json.dumps(feed))

    def test_manual_trial_budget_is_shared_and_no_api_is_sent(self):
        for i in range(5):
            exclusive_json(self.ledger / f'2026-10-24-trial{i}.json', {})
        send = Mock()
        self.assertEqual(self.generate(provider=send)['status'], 'budget_limit')
        send.assert_not_called()

    def test_morning_schedule_uses_new_day_budget_once_without_resetting_previous_reservations(self):
        night = NOW.replace(hour=23, minute=17)
        for i in range(3):
            exclusive_json(self.ledger / f'{night.date().isoformat()}-prior{i}.json', {})
        send = Mock(side_effect=provider)
        blocked = self.generate(now=night, provider=send)
        self.assertEqual(blocked['status'], 'budget_limit')
        send.assert_not_called()
        morning = (night + timedelta(days=1)).replace(hour=0, minute=17)
        feed = self.generate(now=morning, provider=send, feed=blocked)
        self.assertEqual(send.call_count, 3)
        self.assertEqual(feed['status'], 'ready')
        self.assertEqual(len(feed['entries']), 3)
        self.assertEqual(len(list(self.ledger.glob('*.json'))), 6)
        later = self.generate(now=morning.replace(hour=5), provider=send, feed=feed)
        self.assertEqual(send.call_count, 3)
        self.assertEqual(later['status'], 'budget_limit')
        self.assertEqual(later['entries'], feed['entries'])
        self.assertEqual(later['updated_at'], feed['updated_at'])

    def test_failed_persistence_prevents_provider(self):
        send = Mock()
        with self.assertRaises(OSError):
            self.generate(provider=send, persist=Mock(side_effect=OSError('offline')))
        send.assert_not_called()

    def test_rejected_results_use_budget_and_do_not_replace_previous_cards(self):
        previous = self.generate(rows=[row()])
        broken = provider(None, None, dict(article_kind='practice', source_text=EXCERPT))
        broken['grounding'][0]['quote'] = '本文に存在しない引用'
        send = Mock(return_value=broken)
        updated = self.generate(rows=[row(i) for i in range(1, 4)], feed=previous, provider=send)
        self.assertEqual(updated['entries'], previous['entries'])
        self.assertEqual(updated['updated_at'], previous['updated_at'])
        self.assertEqual(updated['status'], 'invalid_outputs')
        self.assertEqual(send.call_count, 2)

    def test_source_gaps_do_not_call_model_and_can_try_next_publisher(self):
        send = Mock(side_effect=provider)
        read = Mock(side_effect=['tiny', EXCERPT])
        feed = self.generate(rows=[row(), row(1)], reader=read, provider=send)
        self.assertEqual(len(feed['entries']), 1)
        self.assertEqual(send.call_count, 1)

    def test_rejection_logs_fixed_reason_and_phase_without_source_or_raw_output(self):
        secret = 'PRIVATE_SOURCE_AND_API_KEY'
        def invalid(*args):
            value = provider(*args)
            value['grounding'][0]['quote'] = secret
            return value
        with self.assertLogs('collector.daily_cards', level='WARNING') as logs:
            feed = self.generate(rows=[row()], provider=invalid)
        diagnostic = json.loads(logs.records[0].getMessage())
        self.assertEqual(diagnostic, dict(event='daily_card_rejected', attempt=1,
            phase='validation', reason='grounding_quote'))
        self.assertEqual(feed['status'], 'invalid_outputs')
        self.assertNotIn(secret, str(logs.output) + json.dumps(feed))
        self.assertNotIn('diagnostics', feed)

    def test_response_rejections_are_allowlisted_and_unknown_messages_are_redacted(self):
        send = Mock(side_effect=[Rejected('incomplete_response'),
            Rejected('PRIVATE_KEY\n::warning::injected'), Rejected('result_schema')])
        with self.assertLogs('collector.daily_cards', level='WARNING') as logs:
            feed = self.generate(provider=send)
        records = [json.loads(r.getMessage()) for r in logs.records]
        self.assertEqual(records, [dict(event='daily_card_rejected', attempt=i + 1,
            phase='response', reason=reason) for i, reason in enumerate(
                ['incomplete_response', 'invalid_result', 'result_schema'])])
        self.assertEqual(send.call_count, 3)
        self.assertEqual(len(list(self.ledger.glob('*.json'))), 3)
        self.assertEqual(feed['entries'], [])
        self.assertNotIn('PRIVATE_KEY', str(logs.output))
        self.assertNotIn('::warning::', str(logs.output))

    def test_valid_generation_emits_no_rejection_diagnostic(self):
        with self.assertNoLogs('collector.daily_cards', level='WARNING'):
            feed = self.generate(rows=[row()])
        self.assertEqual(feed['status'], 'ready')

    def test_language_field_is_logged_without_content_and_next_cards_are_kept(self):
        calls = []
        def send(*args):
            card = provider(*args)
            if not calls:
                card['diagram']['nodes'][1] = 'PRIVATE_SOURCE_AND_API_KEY'
            calls.append(True)
            return card
        with self.assertLogs('collector.daily_cards', level='WARNING') as logs:
            feed = self.generate(provider=send)
        self.assertEqual([json.loads(r.getMessage()) for r in logs.records], [dict(
            event='daily_card_rejected', attempt=1, phase='validation',
            reason='invalid_language', field='diagram.nodes.1')])
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(list(self.ledger.glob('*.json'))), 3)
        self.assertEqual(feed['status'], 'ready')
        self.assertEqual(len(feed['entries']), 2)
        self.assertNotIn('PRIVATE_SOURCE_AND_API_KEY', str(logs.output) + json.dumps(feed))
        self.assertNotIn('diagnostics', feed)

    def test_response_field_metadata_is_never_logged_even_if_modified(self):
        errors = [Rejected('invalid_language', field='title'),
                  Rejected('invalid_text'), Rejected('PRIVATE_KEY')]
        errors[1].field = 'PRIVATE_KEY\n::warning::injected'
        errors[2].field = ['PRIVATE_KEY']
        with self.assertLogs('collector.daily_cards', level='WARNING') as logs:
            self.generate(provider=Mock(side_effect=errors))
        records = [json.loads(r.getMessage()) for r in logs.records]
        self.assertTrue(all('field' not in r for r in records))
        self.assertNotIn('PRIVATE_KEY', str(logs.output))
        self.assertNotIn('::warning::', str(logs.output))

    def test_validation_log_rechecks_allowlist_for_modified_field_metadata(self):
        errors = [Rejected('invalid_language'), Rejected('invalid_text'), Rejected('PRIVATE_KEY')]
        for error, field in zip(errors, ['PRIVATE_KEY\n::warning::injected', ['PRIVATE_KEY'], 'title']):
            error.field = field
        with patch('collector.daily_cards.validate_result', side_effect=errors):
            with self.assertLogs('collector.daily_cards', level='WARNING') as logs:
                feed = self.generate()
        records = [json.loads(r.getMessage()) for r in logs.records]
        self.assertTrue(all(r['phase'] == 'validation' and 'field' not in r for r in records))
        self.assertEqual(records[-1]['reason'], 'invalid_result')
        self.assertEqual(feed['entries'], [])
        self.assertNotIn('PRIVATE_KEY', str(logs.output))
        self.assertNotIn('::warning::', str(logs.output))

    def test_text_detail_is_fixed_and_rechecked_without_payload(self):
        errors = [Rejected('invalid_text', field='diagram.nodes.2', detail='too_long'),
                  Rejected('invalid_text', field='diagram.nodes.1'),
                  Rejected('invalid_language', field='title', detail='empty')]
        errors[1].detail = ['PRIVATE_KEY\n::warning::injected']
        with patch('collector.daily_cards.validate_result', side_effect=errors):
            with self.assertLogs('collector.daily_cards', level='WARNING') as logs:
                feed = self.generate()
        records = [json.loads(r.getMessage()) for r in logs.records]
        self.assertEqual(records[0]['detail'], 'too_long')
        self.assertNotIn('detail', records[1])
        self.assertNotIn('detail', records[2])
        self.assertNotIn('PRIVATE_KEY', str(logs.output))
        self.assertNotIn('detail', json.dumps(feed))

    def test_candidate_failure_keeps_two_stable_cards_with_one_daily_trial(self):
        variants = []
        def send(model, key, article):
            self.assertTrue(list(self.ledger.glob('2026-10-24-*.json')))
            variants.append(article['_generation_variant'])
            value = provider(model, key, article)
            if article['_generation_variant'] == 'short_diagram_v1':
                value['diagram']['nodes'] = ['入力を渡す', '処理を行う', 'あ' * 36]
            return value
        config = {**CONFIG, 'generation_candidate': 'short_diagram_v1'}
        with self.assertLogs('collector.daily_cards', level='INFO') as logs:
            feed = self.generate(config=config, provider=send)
        self.assertEqual(variants, ['short_diagram_v1', 'stable', 'stable'])
        self.assertEqual(len(list(self.ledger.glob('*.json'))), 3)
        self.assertEqual(len(feed['entries']), 2)
        self.assertEqual(feed['status'], 'ready')
        diagnostics = [json.loads(r.getMessage()) for r in logs.records]
        rejected = [r for r in diagnostics if r['event'] == 'daily_card_rejected']
        self.assertEqual(rejected[0]['field'], 'diagram.nodes.2')
        self.assertEqual(rejected[0]['detail'], 'too_long')
        self.assertEqual([r['variant'] for r in diagnostics if r['event'] == 'daily_card_accepted'],
                         ['stable', 'stable'])
        self.generate(config=config, provider=send, feed=feed)
        self.assertEqual(len(variants), 3)
        for private in ('_generation_variant', 'grounding', 'source_text', 'too_long'):
            self.assertNotIn(private, json.dumps(feed))

    def test_partial_restart_consumes_trial_reservation_even_when_rejected(self):
        received = []
        def send(model, key, article):
            received.append(article['_generation_variant'])
            return provider(model, key, article)
        config = {**CONFIG, 'generation_candidate': 'short_diagram_v1'}
        self.generate(rows=[row()], config=config,
            provider=Mock(side_effect=Rejected('incomplete_response')))
        feed = self.generate(config=config, provider=send)
        self.assertEqual(received, ['stable', 'stable'])
        self.assertEqual(len(feed['entries']), 2)
        self.assertEqual(len(list(self.ledger.glob('*.json'))), 3)
        self.generate(config=config, provider=send, now=NOW + timedelta(days=1), feed=feed)
        self.assertEqual(received[2:], ['short_diagram_v1', 'stable', 'stable'])

    def test_prior_manual_reservation_or_rollback_does_not_add_candidate_calls(self):
        exclusive_json(self.ledger / '2026-10-24-manual-abcdef123456.json', {})
        variants = []
        def send(model, key, article):
            variants.append(article['_generation_variant'])
            return provider(model, key, article)
        self.generate(config={**CONFIG, 'generation_candidate': 'short_diagram_v1'}, provider=send)
        self.assertEqual(variants, ['stable', 'stable'])
        self.generate(config={**CONFIG, 'generation_candidate': 'off'},
                      provider=send, now=NOW + timedelta(days=1))
        self.assertEqual(variants[2:], ['stable'] * 3)
        with self.assertRaises(ValueError):
            configuration({**CONFIG, 'generation_candidate': 'unknown'})

    def test_variant_dispatch_keeps_stable_request_and_metadata_private(self):
        article = dict(title='人工のテスト記事', _generation_variant='stable')
        with patch('collector.daily_cards.request_card') as request:
            daily_provider('model', 'secret', article)
            request.assert_called_once_with('model', 'secret', {'title': '人工のテスト記事'}, prompt=DAILY_PROMPT)
        with patch('collector.daily_cards.request_card') as request:
            daily_provider('model', 'secret', {**article, '_generation_variant': 'short_diagram_v1'})
            request.assert_called_once_with('model', 'secret', {'title': '人工のテスト記事'},
                                           prompt=DAILY_PROMPT, short_diagram=True)

    def test_429_stops_without_retry_and_persists_stop_marker(self):
        send = Mock(side_effect=HTTPError('https://example.com', 429, 'limit', {}, None))
        persist = Mock()
        feed = self.generate(provider=send, persist=persist)
        self.assertEqual(feed['status'], 'rate_limit')
        self.assertTrue((self.ledger / '2026-10-24.stop').exists())
        self.assertEqual(persist.call_count, 2)
        self.generate(provider=send)
        self.assertEqual(send.call_count, 1)

    def test_free_tier_gate_expiry_and_paid_model_fail_closed(self):
        for change in ({'ENABLE_GEMINI': 'false'}, {'GEMINI_BILLING_DISABLED': 'false'},
                       {'GEMINI_MODEL': 'paid'}, {'GEMINI_FREE_TIER_REVIEWED_ON': '2026-08-01'}):
            send = Mock()
            with self.subTest(change=change):
                self.assertEqual(self.generate(env={**ENV, **change}, provider=send)['status'], 'generation_paused')
                send.assert_not_called()

    def test_candidates_skip_duplicates_future_unsafe_and_old_and_prefer_publishers(self):
        rows = [row(), row(), row(1), row(2, 'github.blog', 'GitHub Blog AI & ML'),
                {**row(3), 'published_at': (NOW + timedelta(days=1)).isoformat()},
                {**row(4), 'published_at': (NOW - timedelta(days=60)).isoformat()},
                {**row(5), 'url': 'https://zenn.dev@127.0.0.1/private'},
                {**row(6), 'published_at': None}]
        selected = candidates(rows, empty_feed(), CONFIG, NOW)
        self.assertEqual([r['url'] for r in selected], [row()['url'], row(2, 'github.blog')['url'], row(1)['url']])

    def test_success_is_not_regenerated_next_day_and_timestamp_is_honest(self):
        feed = self.generate(rows=[row()])
        send = Mock()
        after = self.generate(rows=[row()], feed=feed, provider=send, now=NOW + timedelta(days=1))
        send.assert_not_called()
        self.assertEqual(after['status'], 'no_new')
        self.assertEqual(after['updated_at'], feed['updated_at'])
        self.assertNotEqual(after['checked_at'], feed['checked_at'])

    def test_known_guide_misclassification_and_unsupported_mobile_are_rejected(self):
        guide = {**row(), 'title': 'How to continue a Copilot session'}
        def wrong(*args):
            value = provider(*args); value['changed'] = '新発表です。引き継ぎできます。'
            return value
        feed = self.generate(rows=[guide], provider=wrong)
        self.assertEqual(feed['entries'], [])
        self.assertEqual(feed['status'], 'invalid_outputs')

    def test_invalid_cached_feed_never_silently_becomes_empty(self):
        feed = self.generate(rows=[row()])
        for mutate in (lambda f: f['entries'][0].update(url='javascript:alert(1)'),
                       lambda f: f['entries'][0]['card']['comments'][0].update(reply_to=0),
                       lambda f: f['entries'].append(deepcopy(f['entries'][0]))):
            bad = deepcopy(feed); mutate(bad)
            with self.assertRaises(ValueError):
                checked_feed(bad)

    def test_configuration_and_prompt_do_not_claim_human_review(self):
        bad = {**CONFIG, 'daily_requests': 99}
        with self.assertRaises(ValueError): configuration(bad)
        self.assertIn('機械抽出した本文の一部', DAILY_PROMPT)
        self.assertIn('人物ごとの方言・敬語／ため口・一人称', DAILY_PROMPT)
        self.assertNotIn('関西弁まじりの短い掛け合い', DAILY_PROMPT)
        self.assertNotIn('人が確認して要点化した資料です', DAILY_PROMPT)

    def test_article_extraction_prefers_actual_post_body_over_related_article_cards(self):
        html = '<main><section class="post__content">Actual article body.<div class="post-content-cta">Advertisement.</div></section><article>Unrelated new product.</article></main>'
        reader = lambda url, limit: 'User-agent: *\nAllow: /' if url.endswith('/robots.txt') else html
        self.assertEqual(article_text('https://github.blog/a/', ['github.blog'], reader=reader), 'Actual article body.')
        html = '<section class="post__content"><img src="video-cover.jpg"></section><article>Unrelated new product.</article>'
        self.assertEqual(article_text('https://github.blog/a/', ['github.blog'], reader=reader), '')
