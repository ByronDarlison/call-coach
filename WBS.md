# Work breakdown: Call Coach advances accurately during unscripted calls

Work Card ByronDarlison/ai-config issue 2126. Base `5a0c3c3`. Each line names the code and the test that prove it.

## Fixes

- [x] A. Ask next is the earliest open question not yet asked, in list order. `callcoach/app.py` `Session.next_item`. `tests/test_unscripted.py` `test_earliest_open_after_out_of_order`, `test_back_badge`.
- [x] A. Closing guard while a length is set, two sections exist, and the nudge has not fired. Same method. `test_closing_wait_before_nudge`, `test_closing_after_nudge`, `test_no_length_no_guard`.
- [x] A. A jump stays at 0.85 and 0.3, never into the guarded Closing section, and never onto `early_answer`. `test_jump_never_into_guarded_closing`.
- [x] A. Closing guard also drops an override or a queued pick. `test_override_into_closing_skipped_before_nudge`, `test_queue_into_closing_skipped_before_nudge`.
- [x] B. `generic_turn` blocks the main path, the retry path, and the re-ask path. `callcoach/app.py` `classify_interviewer`, `find_reask`. `test_generic_aside_no_retry_no_reask_call`, `test_generic_aside_never_matches_main_path`.
- [x] B. A distant match needs 0.9 and a margin of 0.3. A rejected match is unclear, not off-list. `test_distant_match_needs_0_9_and_0_3`, `test_rejected_match_is_unclear_not_off_list`.
- [x] D. One window per ask. A re-ask inside an open window does not open another. A re-ask after another question, or after 60 lines, does. `Session.windows`. `test_separate_windows_per_ask`, `test_reask_inside_open_window_one_window`, `test_reask_after_other_question_new_window`, `test_reask_after_cap_new_window`, `test_late_reask_window_excludes_intervening_lines`, `test_window_cap_60`.
- [x] C. A question with several lines ticks when part 0 is covered. Other lines never block. `part_share` is ignored. `callcoach/jev.py` `apply_parts`, `apply_scores`. `test_first_line_ticks_multiline`, `test_sub_items_cannot_tick_without_part0`, `test_single_line_still_0_45`, `test_parts_state_snapshot`.
- [x] E. Evidence outside a question's own windows sets `early_answer` and does not tick. A hand tick clears it. Old saves keep `jev, answered elsewhere`. `test_early_answer_flag_no_tick`, `test_early_answer_cleared_by_hand_tick`, `test_stop_elsewhere_becomes_early_answer`, `test_old_state_without_new_fields_loads`.
- [x] Not checked. An open window shows nothing. Three failures on a closed window show the row tag and do not change the status line. A later complete result clears it. A partial reply is not usable. A low complete result shows no words. Stop sets the tag and the status sentence. `test_open_window_failure_shows_nothing`, `test_closed_window_three_failures_not_checked`, `test_partial_reply_is_not_usable`, `test_later_complete_result_clears`, `test_stop_failure_sets_not_checked_and_status`, `test_low_complete_result_no_words`, `test_not_checked_on_failed_final`.
- [x] Diagnostics. `raw_best` and `scope_best` are recorded before the scope gate. `decision_support` binds each counted pass to its window, revision, lines, score, scope, and part 0. `test_scope_low_records_raw_best`.
- [x] Off-topic oracle. Each support entry is checked on its own. The earlier counterexample fails. A revision mismatch fails. Empty evidence lines fail. Two good windows pass even when `decision_lines` is their union. `test_offtopic_predicates_counted`, `test_revision_mismatch_fails_off_topic`, `test_empty_support_lines_fail_off_topic`, `test_two_window_union_is_valid`, `test_two_window_tick_checks_both_passes`, `test_tick_without_supporting_evidence_fails`.
- [x] Trace hook. `jev.trace` stays None. Calls use keyword arguments, numbers and fixed words only, and swallow exceptions. `test_trace_hook_numbers_only`, `test_app_never_sets_trace`, `test_trace_lines_match_allowlist`.
- [x] Replay script. `scripts/replay_call.py`. Read-only state, temporary home, output allowlist, caps, no questions file. `tests/test_replay_script.py`.
- [x] Page words. `callcoach/static/index.html` uses `textContent` for the new labels. No `innerHTML`.
- [x] README describes the changed Ask next, windows, first-line tick, and early-answer behaviour.
- [x] Injection line and the other speaker. `test_injection_line_cannot_tick_or_steer`, `test_other_speaker_never_marks_a_question_asked`.

## Test groups named by the card

- [x] Queue order, including out-of-order asks and the back badge. `tests/test_unscripted.py`.
- [x] Retry matching and the short-turn guard. `tests/test_unscripted.py`.
- [x] Per-ask windows and the 60-line cap. `tests/test_unscripted.py`.
- [x] Multipart scoring on part 0. `tests/test_unscripted.py`.
- [x] Early evidence and the hand tick. `tests/test_unscripted.py`.
- [x] Final scoring, not checked, and the status sentence. `tests/test_unscripted.py`.
- [x] Closing guard, including overrides and the queue. `tests/test_unscripted.py`.
- [x] One invented transcript with the named shapes. `tests/fixtures_unscripted.py`.
- [x] Existing order, re-ask, answer timing, scoring cache, planned length, and screen share suites still pass. `tests/test_core.py`, `tests/test_reask_and_parts.py`, `tests/test_answer_timing.py`, `tests/test_scoring_cache.py`, `tests/test_planned_length.py`, `tests/test_screen_share.py`.
- [x] Full suite: `.venv/bin/python -m unittest discover -s tests -t .`. 409 tests, OK.

## Repair 1

- [x] Outside stub mode the replay loads config, turns dev off, and applies `thresholds` the same way startup does, then builds Jev. No server, audio, or writer. `scripts/replay_call.py` `_load_runtime`. `tests/test_replay_script.py` `test_settings_load_and_jev_off`.
- [x] If `new_jev` leaves `app.jev` as None, the replay emits `RESULT ERROR class=JevOff` and exits 2 before the first line. Same test.
- [x] `GATE engaged` passes only when requests are above 0 and some question has a window. `GATE expect` fails when `GATE engaged` fails. `not_checked` counts as an offer only when a request was made. `test_engaged_fails_expect_when_no_request`.
- [x] The outgoing host is the host frozen from loaded settings. The body keys are the keys `JevClient._ask` posts, checked on `client.post`. A changed host or a changed key set aborts. `test_guard_aborts_on_changed_host_and_body`.
- [x] One `REQ` line per known purpose, from the client's usage counters, with spaces written as underscores. `test_req_lines_match_allowlist`.

## Repair 2

- [x] A support revision is one the window recorded at scoring time. The oracle does not recompute it from the final window. Each cause counts once per tick: `tick_no_support`, `tick_missing_field`, `tick_rev_mismatch`, `tick_empty_lines`. `test_growing_open_window_keeps_an_honest_tick`, `test_revision_mismatch_fails_off_topic`, `test_empty_support_lines_fail_off_topic`, `test_missing_support_field_fails_off_topic`, `test_tick_without_supporting_evidence_fails`.
- [x] A generic turn's asked mark is counted as `generic_listed`, `generic_followup`, or `generic_offlist`. A listed match on a generic turn stays unmarked. A clear none records an off-list item. `test_generic_aside_never_matches_main_path`, `test_generic_clear_none_records_off_list_not_a_listed_question`, `test_generic_counts_split_listed_from_off_list`.
- [x] An open window's `lens` is the span from its start through the last line. `test_open_window_lens_reaches_the_last_line`.
- [x] `COUNT ticks_auto` and `COUNT ticks_checked` name the oracle's denominator. Same test.

## Repair 3

- [x] A scope-blocked answer heard twice, on different revisions, inside a closed own window sets `early_answer` and does not tick. One result, or an open window, stays silent. A hand tick clears it. A single-line question uses the answered score. `callcoach/jev.py` `note_scope_blocked`, `offer_scope_blocked`. `tests/test_unscripted.py` `test_scope_blocked_twice_in_closed_window_offers_early_answer`, `test_scope_blocked_once_stays_silent`, `test_scope_blocked_open_window_stays_silent`, `test_scope_blocked_offer_never_ticks_and_hand_tick_clears`, `test_single_line_uses_answered_for_scope_blocked`.
- [x] `COUNT scope_blocked_offers` is the number of questions currently offered by that rule. `scripts/replay_call.py`. `tests/test_replay_script.py` `test_open_window_lens_reaches_the_last_line`.

## Repair 4

- [x] The over-cap count is `tick_window_over_cap`, so a failing gate prints a COUNT line the allowlist keeps. `test_every_tally_count_prints_when_the_gate_fails`.
- [x] A window's effective end is at most 60 lines after its start, in the stored span, in scoring, in the oracle and in `lens`, including a window nothing else closed. `test_tick_after_a_long_silence_stays_inside_the_cap`.

## Repair 5

- [x] Lines after a window cap, and any line outside that question's windows, are scored as out-of-window evidence on the existing passes. A complete result at the early-answer bar sets `early_answer` and does not tick. `test_answer_after_the_cap_is_offered_not_ticked`, `test_answer_after_the_cap_is_offered_at_stop`.
- [x] `COUNT late_answer_offers` is the number of questions offered from evidence after the ask. `scripts/replay_call.py`. `tests/test_replay_script.py` `test_open_window_lens_reaches_the_last_line`.

## Repair 6

- [x] An automatic tick cites append-only scoring events. The oracle reads that log, including the raw window length, and rejects a substituted scope, an 80-line window, changed lines, NaN, bool, infinity, and singular fields that do not match the last event. Two windows stay valid. A hand-back keeps the events. `tests/test_unscripted.py` `OracleTests`.
- [x] Replay gates fail on a listed generic match, Closing before the nudge, a changed settings hash, a changed state hash, a dropped line, and any tally count. Caps cannot rise past 4,000 attempts or 25,000,000 tokens. The token and missing-usage limits stop at the limit. A `ReplayAbort` from a Stop job ends the run. Reset clears nested follow-ups. `tests/test_replay_script.py`.
- [x] One invented transcript plays the named shapes and the oracle passes. `tests/fixtures_unscripted.py` `journey`. `tests/test_unscripted.py` `test_one_transcript_covers_the_unscripted_shapes`.
- [x] Full suite: `.venv/bin/python -m unittest discover -s tests -t .`. 374 tests, OK.

## Repair 7

- [x] An open automatic asked question is offered, and never ticked, when the log holds a complete qualifying event that its counted passes do not cite. A contradiction reopen is no exception. A failed, suspect, or changed line, an over-cap span, a line outside the event's own bounds, a cited event, and a hand tick do not leave the offer up. `tests/test_unscripted.py` `OnceHeardTests`.
- [x] A scope-gated reply, latest talk after the ask, an outside reply, and a final outside or whole-call reply each append one event. The aggregated Stop dictionary does not feed `raw_best`. Two final replies are not stored as one event. `OnceHeardTests`.
- [x] Replay prints `COUNT open_q` for every open listed question that was asked, and `COUNT once_heard_offers`. `scripts/replay_call.py`.
- [x] Full suite: `.venv/bin/python -m unittest discover -s tests -t .`. 386 tests, OK.

## Repair 8

- [x] A cited id is read from the append-only log. An index that disagrees, an open window whose own lines span more than 60, and a tick that cites an offer-only event each fail. `tests/test_unscripted.py` `OracleTests`.
- [x] The settings hash is taken before the client and checked before every post. A difference aborts with no further post, and a restore does not clear it. A saved call that records host and model must still name them. `tests/test_replay_script.py`.
- [x] `invalidate` clears an offer when the rewritten line was its last valid source, and keeps it when another source remains. `OnceHeardTests`.
- [x] Full suite: `.venv/bin/python -m unittest discover -s tests -t .`. 399 tests, OK.

## Repair 9

- [x] A question or follow-up starts with `late_answer` false, including one loaded from an old save. The offer refresh reads it with a default, and one question that raises does not stop the questions after it. Closed AskEvent windows, not a hand-assigned span, keep the offer when one qualifying source remains and clear it when every source was rewritten. `tests/test_unscripted.py` `OnceHeardTests`.
- [x] A saved model and a saved host are checked on their own, before a request. The settings file must have been modified before the start time stored inside the call. Otherwise the run prints `COUNT provenance_established=0` and `RESULT ABORT` with no request. The per-post settings hash stays. `tests/test_replay_script.py`.
- [x] Full suite: `.venv/bin/python -m unittest discover -s tests -t .`. 409 tests, OK.

## Gates this session can prove

- [x] Public synthetic coverage on invented data.
- [x] No new `innerHTML`, `insertAdjacentHTML`, or `outerHTML` in `callcoach/static/index.html`. The grep returned no lines.
- [x] `SCORING_VERSION` is `2026-12-11.1`.
- [x] No new endpoint, dependency, or stored file.

## Gates this session cannot prove

- [ ] Private replay, screenshots at 1280 and 375, keyboard checks, and the installed-copy walkthrough. Those are Delilah's.

## Recording recovery (Work Card 2768)

- [x] Build separate `bin/cc-capture` and `bin/cc-devices` from `capture/main.swift`. Device lists, permissions and doctor recording use the second executable. The authenticated `/api/ping` route checks sign-in. During a call `/api/devices` returns the selected devices without launching a helper.
- [x] Supervise capture within the existing `Pipeline`. Restart after exit or sustained frame loss, retain the selected devices, back off for at most five seconds and continue until Stop. Wait for three seconds of steady frames before ending an interruption and resetting backoff. When one stream remains silent, keep its warning and the other stream recording. A disconnected microphone is monitored through AVFoundation and restored once it returns. System-default selection stays a default choice.
- [x] Keep one clock, drain and finalize each helper's buffers before restarting, discard incomplete frames, and record unscored interruption markers in the page, transcript and both results formats. Aggregate repeated losses between transcribed speech, count only missed time and preserve the call clock across sleep.
- [x] Build `bin/CCRecordingAlert.app`. Open after ten seconds of interruption at a moment when no selected stream is recording, allow Hide, close after three seconds of steady frames on either stream, on Stop or parent exit. Report restart and recovery on the page.
- [x] Fake lifecycle tests cover device paths, restart, persistent partial loss, repeated refusals, alert lifecycle, truncated frames, Stop during recovery, and unchanged initial Start failure. Regression cases also cover device disconnect and return, system default, partial recovery, unexpected supervisor and callback faults, stable gap delivery, and initial Stop during a hung helper. Real capture and native alert placement require the parent session's manual checks.
