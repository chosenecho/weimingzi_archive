"""Run focused tests with historical function bodies, without touching the checkout."""
from __future__ import annotations

from contextlib import closing, nullcontext
from datetime import datetime, timezone
import sqlite3
import tempfile

import ast
import io
import json
import inspect
import re
import shutil
import subprocess
import sys
import unittest
from types import FunctionType
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
import test_properties
import test_delta_packaging
import test_restore
import test_polished
import test_replay
import test_publish_git

CASES = [
    ("5d927cd", test_properties.package_delta, "bootstrap_indexes", test_properties.Properties,
     "test_bootstrap_keeps_every_published_asr_row", "lost published ASR rows"),
    ("5d927cd", test_properties.package_delta, "bootstrap_indexes", test_properties.Properties,
     "test_bootstrap_preserves_asr_and_archive_provenance", "lost original release tag"),
    ("6cf37cd", test_properties.export_policy, "assert_public", test_properties.Properties,
     "test_prose_backslashes_distinct_from_network_paths", "Sensitive string at output"),
    ("6cf37cd", test_properties.export_policy, "_private_url", test_properties.Properties,
     "test_url_placeholders_distinct_from_internal_hosts", "Private URL at output"),
    ("6cf37cd", test_properties.export_policy, "sanitize_database", test_properties.Properties,
     "test_sql_json_escapes_do_not_create_network_paths", "Sensitive string at videos.raw_json"),
    ("5d927cd", test_properties.export_policy, "assert_public", test_properties.Properties,
     "test_private_url_spelling_does_not_change_export_decision", "ValueError not raised"),
    ("5d927cd", test_properties.polished_export, "prepare_polished", test_properties.Properties,
     "test_polished_paths_unique_after_extension_and_case_normalization", "ValueError not raised"),
    ("5d927cd", test_properties.restore, "restore_single_release", test_replay.ReplayProperties,
     "test_ambiguous_baselines_cannot_authorize_delta", "ValueError not raised"),
    ("5d927cd", test_properties.restore, "restore_single_release", test_replay.ReplayProperties,
     "test_delta_requires_complete_ancestor_chain_and_scope", "ValueError not raised"),
    ("5d927cd", test_properties.restore, "restore_single_release", test_replay.ReplayProperties,
     "test_missing_ancestor_payload_blocks_only_matching_scope", "RuntimeError not raised"),
    ("5d927cd", test_properties.export_policy, "export_asr_db", test_properties.Properties,
     "test_asr_private_diagnostics_are_never_decoded", "Could not decode to UTF-8 column"),
    ("5d927cd", test_properties.publish_state, "publish_packages", test_properties.Properties,
     "test_remote_confirmation_uses_verified_digests", "RuntimeError not raised"),
    ("6d902b1", test_properties.release_metadata, "update_repo_metadata", test_properties.Properties,
     "test_asr_delta_recomputes_shared_paths_in_both_directions", "stale shared ASR paths"),
    ("6d902b1", test_polished.polished_export, "prepare_polished", test_polished.PolishedTests,
     "test_dotted_outputs_replace_only_transcript_extension", "Duplicate rendered markdown path"),
    ("5d927cd", test_properties.package_delta, "list_remote_release_tags", test_properties.Properties,
     "test_delta_tags_respect_drafts_beyond_first_two_pages", "missed older remote tag"),
    ("5d927cd", test_properties.package_delta, "list_remote_release_tags", test_properties.Properties,
     "test_delta_tag_lookup_distinguishes_empty_from_failed", "not raised"),
    ("5d927cd", test_properties.restore, "validate_sqlite", test_properties.Properties,
     "test_generated_creator_columns_are_checked", "ValueError not raised"),
    ("5d927cd", test_properties.restore, "validate_sqlite", test_properties.Properties,
     "test_restore_requires_exact_creator_regardless_of_collation", "ValueError not raised"),
    ("5d927cd", test_properties.export_policy, "sanitize_database", test_properties.Properties,
     "test_public_sql_rejects_creator_aliases", "ValueError not raised"),
    ("5d927cd", test_properties.restore, "merge_delta_sqlite_db", test_properties.Properties,
     "test_colliding_comment_search_keys_follow_surviving_rows", "colliding FTS key lost a surviving comment"),
    ("69d56a4", test_properties.publish_state, "PublishBackend.release", test_properties.Properties,
     "test_draft_lookup_across_pages", "missing draft fallback"),
    ("7e3e036", test_properties.restore, "download_file", test_properties.Properties,
     "test_short_first_response_resumes_before_replacement", "short response was installed"),
    ("5d927cd", test_properties.restore, "download_file", test_properties.Properties,
     "test_invalid_partial_response_never_replaces_destination", "OSError not raised"),
    ("5d927cd", test_properties.restore, "download_file", test_properties.Properties,
     "test_416_replay_is_not_new_progress", "repeated prefix exhausted retry budget"),
    ("5d927cd", test_properties.restore, "download_file", test_properties.Properties,
     "test_last_416_preserves_http_error", "AssertionError"),
    ("5d927cd", test_properties.release_metadata, "update_repo_metadata", test_properties.Properties,
     "test_asr_promotion_preserves_independent_archive", "unrelated archive stats changed"),
    ("5d927cd", test_properties.archive_common, "validate_manifest", test_properties.Properties,
     "test_control_names_disjoint_from_payloads", "ValueError not raised"),
    ("5d927cd", test_properties.restore, "parse_checksums", test_properties.Properties,
     "test_checksum_conflicts_are_order_independent", "ValueError not raised"),
    ("5d927cd", test_properties.publish_state, "_verify_package", test_properties.Properties,
     "test_publish_rejects_conflicting_checksums_before_upload", "ValueError not raised"),
    ("5d927cd", test_properties.restore, "restore_single_release", test_replay.ReplayProperties,
     "test_restore_uses_verified_archive_when_path_changes", "reopened archive path after verification"),
    ("5d927cd", test_properties.restore, "restore_single_release", test_replay.ReplayProperties,
     "test_conflicting_changes_sum_preserves_applied_chain", "ValueError not raised"),
    ("5d927cd", test_properties.publish_state, "publish_packages", test_publish_git.PublishGit,
     "test_multistream_retry_resumes_partial_release", "partial release was forgotten"),
    ("5d927cd", test_properties.publish_state, "publish_packages", test_publish_git.PublishGit,
     "test_callback_failure_leaves_checkout_and_release_untouched", "partial metadata reached checkout"),
    ("5d927cd", test_properties.publish_state, "publish_packages", test_publish_git.PublishGit,
     "test_push_retry_reaches_original_commit", "remote still points at baseline"),
    ("5d927cd", test_properties.publish_state, "publish_packages", test_publish_git.PublishGit,
     "test_concurrent_publisher_rejected_before_backend", "RuntimeError not raised"),
    ("5d927cd", test_properties.release_metadata, "update_repo_metadata", test_properties.Properties,
     "test_first_post_creates_missing_archive_catalog", "Expected existing catalog CSV"),
    ("5d927cd", test_properties.release_metadata, "update_repo_metadata", test_properties.Properties,
     "test_promotion_rejects_changes_divergence_before_writes", "ValueError not raised"),
    ("5d927cd", test_properties.package_delta, "bootstrap_indexes", test_polished.PolishedTests,
     "test_polished_baseline_package_promote_restore_and_delta_roundtrip", "JSONDecodeError"),
    ("5d927cd", test_properties.entity_index, "load_item_index", test_properties.Properties,
     "test_unicode_separators_survive_index_roundtrip", "JSONDecodeError"),
    ("5d927cd", test_properties.restore, "restore_single_release", test_replay.ReplayProperties,
     "test_unicode_separators_survive_verified_changes", "JSONDecodeError"),
    ("5d927cd", test_properties.entity_index, "entity_record", test_properties.Properties,
     "test_file_size_and_digest_describe_one_read", "mixed fingerprint observations"),
    ("0617cae", test_properties.package_archive, "build_merged_sanitized_db", test_properties.Properties,
     "test_archive_database_files_fts_same_priority", "stale comments from present carriers"),
    ("0617cae", test_properties.archive_common, "validate_manifest", test_properties.Properties,
     "test_youtube_baseline_accepts_generated_markdown_and_v1_kind", "Invalid asset tier/kind"),
    ("5d927cd", test_properties.source_snapshot, "create_snapshot", test_properties.Properties,
     "test_snapshot_rejects_same_size_and_mtime_mutations", "RuntimeError not raised"),
    ("5d927cd", test_properties.source_snapshot, "create_snapshot", test_properties.Properties,
     "test_snapshot_rejects_database_commits", "RuntimeError not raised"),
    ("5d927cd", test_properties.source_snapshot, "create_snapshot", test_properties.Properties,
     "test_snapshot_observes_file_set_under_lock", ("RuntimeError not raised", "missing second discovery")),
    ("5d927cd", test_properties.source_snapshot, "create_snapshot", test_properties.Properties,
     "test_interrupted_input_staging_retries_preserving_evidence", "lost interrupted evidence"),
    ("5d927cd", test_properties.export_policy, "verify_text_file_sanitized", test_properties.Properties,
     "test_sanitization_errors_do_not_echo_rejected_text", "rejected content exposed in diagnostic"),
    ("5d927cd", test_properties.export_policy, "export_asr_db", test_properties.Properties,
     "test_invalid_sql_values_do_not_replace_last_good_export", "failed export replaced destination"),
    ("5d927cd", test_properties.package_archive, "build_merged_sanitized_db", test_properties.Properties,
     "test_invalid_sql_values_do_not_replace_last_good_export", "failed export replaced destination"),
    ("5d927cd", test_properties.export_policy, "export_polished_db", test_properties.Properties,
     "test_failed_database_export_preserves_previous_snapshot", "failed export replaced destination"),
    ("5d927cd", test_properties.restore, "resolve_latest_tags_by_module", test_properties.Properties,
     "test_fallback_restores_historical_asr_backfill_after_v1", "Mixed implicit and explicit"),
    ("5d927cd", test_properties.restore, "resolve_latest_tags_by_module", test_properties.Properties,
     "test_fallback_rejects_wrong_manifest_tag", "RuntimeError not raised"),
    ("5d927cd", test_properties.restore, "restore_single_release", test_replay.ReplayProperties,
     "test_restore_parses_the_verified_control_bytes", "JSONDecodeError"),
    ("5d927cd", test_properties.restore, "load_restore_state", test_replay.ReplayProperties,
     "test_restore_state_rejects_unknown_schema_before_any_write", "ValueError not raised"),
    ("5d927cd", test_properties.restore, "require_main_database", test_replay.ReplayProperties,
     "test_linked_main_database_cannot_modify_external_file", "RuntimeError not raised"),
    ("5d927cd", test_properties.restore, "restore_single_release", test_replay.ReplayProperties,
     "test_replay_cannot_replace_a_pinned_manifest", "ValueError not raised"),
    ("5d927cd", test_properties.restore, "restore_single_release", test_replay.ReplayProperties,
     "test_explicit_tiers_cannot_claim_full_restore", "partial tiers recorded as full"),
    ("5d927cd", test_properties.restore, "restore_single_release", test_replay.ReplayProperties,
     "test_narrow_replay_cannot_expand_descendant_scope", "ValueError not raised"),
    ("5d927cd", test_properties.restore, "restore_single_release", test_replay.ReplayProperties,
     "test_foreign_asset_in_last_archive_cannot_advance_database", "ValueError not raised"),
    ("5d927cd", test_properties.restore, "restore_single_release", test_replay.ReplayProperties,
     "test_single_release_requires_exclusive_writer", "RuntimeError not raised"),
    ("5d927cd", test_properties.release_metadata, "update_repo_metadata", test_properties.Properties,
     "test_bad_last_delta_leaves_all_streams_untouched", "partial batch promotion"),
    ("5d927cd", test_properties.archive_common, "build_tar_gz", test_properties.Properties,
     "test_excluded_media_and_credentials_rejected_before_writing_tar", "RuntimeError not raised"),
    ("5d927cd", test_properties.publish_state, "publish_packages", test_properties.Properties,
     "test_publish_preserves_unmanaged_staging", "deleted unmanaged staging"),
    ("5d927cd", test_properties.package_delta, "smoke_verify_release", test_properties.Properties,
     "test_polished_smoke_requires_exact_change_set", "RuntimeError not raised"),
    ("5d927cd", test_properties.archive_common, "_initial_index", test_properties.Properties,
     "test_initial_index_preserves_declared_chain", "ValueError not raised"),
    ("5d927cd", test_properties.release_metadata, "promote_baseline_metadata", test_properties.Properties,
     "test_baseline_rejects_unpinned_changes", "ValueError not raised"),
    ("5d927cd", test_properties.release_metadata, "promote_baseline_metadata", test_properties.Properties,
     "test_promote_only_current_stream_and_declared_group", "foreign staged file promoted"),
    ("5d927cd", test_properties.release_metadata, "promote_baseline_metadata", test_properties.Properties,
     "test_stale_baseline_cannot_replace_newer_stream", "ValueError not raised"),
    ("5d927cd", test_properties.release_metadata, "promote_baseline_metadata", test_properties.Properties,
     "test_conflicting_baseline_pin_preserves_every_repo_file", "repository changed before pin check"),
    ("5d927cd", test_properties.publish_state, "_verify_package", test_properties.Properties,
     "test_asset_replacement_cannot_override_manifest_with_new_sums", "ValueError not raised"),
    ("5152c91", test_properties.polished_delta, "detect_polished_delta", test_properties.Properties,
     "test_legacy_polished_source_path_corrected_without_moving_markdown", "missed path-only change"),
    ("5d927cd", test_properties.export_policy, "assert_public", test_properties.Properties,
     "test_private_opt_paths_rejected_in_public_values", "ValueError not raised"),
    ("5d927cd", test_properties.package_delta, "detect_asr_delta", test_properties.Properties,
     "test_asr_rejects_source_change_during_freeze", "RuntimeError not raised"),
    ("5d927cd", test_properties.restore, "restore_single_release", test_replay.ReplayProperties,
     "test_unrelated_stream_survives_replay_and_missing_parent", "RuntimeError not raised"),
    ("5d927cd", test_properties.restore, "restore_single_release", test_replay.ReplayProperties,
     "test_missing_change_list_cannot_skip_comment_replacement_metadata", "FileNotFoundError not raised"),
    ("5d927cd", test_properties.restore, "restore_single_release", test_replay.ReplayProperties,
     "test_replay_invalidates_descendant_claims", "stale descendant completion"),
    ("5d927cd", test_properties.restore, "restore_single_release", test_replay.ReplayProperties,
     "test_interrupted_replay_clears_proof_before_first_write", "stale proof after interrupted replay"),
    ("5d927cd", test_properties.restore, "restore_single_release", test_replay.ReplayProperties,
     "test_preflight_preserves_completed_restore_on_bad_last_asset", "Lists differ"),
    ("5d927cd", test_properties.restore, "restore_single_release", test_replay.ReplayProperties,
     "test_wrong_chain_and_narrow_parent_rejected_before_merge", "ValueError not raised"),
    ("5d927cd", test_properties.publish_state, "PublishBackend.get_release", test_properties.Properties,
     "test_draft_lookup_across_pages", "missing draft fallback"),
    ("5d927cd", test_properties.publish_state, "publish_packages", test_properties.Properties,
     "test_unconfirmed_upload_never_promotes_metadata", "RuntimeError not raised"),
    ("5152c91", test_properties.package_delta, "bootstrap_indexes", test_polished.PolishedTests,
     "test_polished_baseline_package_promote_restore_and_delta_roundtrip", "polished-delta-2026.01.05-2026.01.07' != 'polished-base"),
    ("5d927cd", test_properties.package_delta, "detect_archive_delta",
     test_properties.Properties, "test_bootstrap_includes_standalone_comment_files", "missing standalone comment files"),
    ("6cf37cd", test_properties.restore, "validate_sqlite",
     test_properties.Properties, "test_legacy_nullable_run_creator", "Unexpected creator in database table: pipeline_runs"),
    ("dab6540", test_properties.restore, "fetch_json_with_retry",
     test_properties.Properties, "test_api_credentials_only_sent_to_github_api", "None != 'Bearer sample'"),
    ("dab6540", test_properties.restore, "download_file",
     test_properties.Properties, "test_resume_progress_and_ignored_ranges", "IncompleteRead"),
    ("4b80779", test_properties.package_delta, "detect_archive_delta",
     test_delta_packaging.DeltaAndPublishTests, "test_partial_upstream_preserves_unseen_historical_comments",
     "is not None"),
    ("5d927cd", test_properties.restore, "merge_delta_sqlite_db", test_properties.Properties,
     "test_cleanup_preserves_equivalent_shared_paths", "deleted aliased shared path"),
    ("5d927cd", test_properties.restore, "merge_delta_sqlite_db", test_properties.Properties,
     "test_cleanup_cannot_remove_database_or_foreign_stream", "removed unrelated restore file"),
    ("5d927cd", test_properties.restore, "merge_delta_sqlite_db", test_properties.Properties,
     "test_archive_merge_respects_creator_and_exact_thread", "wrong thread removed from FTS"),
    ("6d902b1", test_properties.restore, "merge_delta_sqlite_db",
     test_restore.RestoreTests, "test_delta_merge_removes_superseded_truncated_files",
     "True is not false"),
]


def historical_function(commit, module, name, *, fixed=False):
    path = "scripts/" + Path(module.__file__).name
    revision = commit if fixed or commit == "5d927cd" else commit + "^"
    source = subprocess.check_output(["git", "show", f"{revision}:{path}"], cwd=ROOT).decode()
    if commit == "5152c91" and name == "bootstrap_indexes":
        # The earlier restore-state schema is incompatible. Isolate just the
        # historical omission: no per-entity provenance after rebuilding.
        revision = "5152c91-mutant"
        assignment = 'record["last_release_tag"] = expected[record["entity_key"]]["last_release_tag"]'
        current = inspect.getsource(getattr(module, name))
        if assignment in source or current.count(assignment) != 1:
            raise AssertionError("Review provenance mutation")
        source = current.replace(assignment, "pass")
    tree = ast.parse(source)
    if "." in name:
        cls, name = name.split(".")
        tree = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls)
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    from collections import Counter, defaultdict
    scope = dict(vars(module), Counter=Counter, defaultdict=defaultdict)
    scope.update(json=json, shutil=shutil, datetime=datetime, timezone=timezone, re=re,
                 format_size=test_properties.archive_common.format_size)
    scope.setdefault("release_dependency", lambda *args: test_properties.release_metadata.release_dependency(*args))
    scope.setdefault("update_release_index", test_properties.archive_common.update_release_index)
    scope.setdefault("sha256_file", test_properties.archive_common.sha256_file)
    scope.setdefault("sanitize_database", test_properties.export_policy.sanitize_database)
    scope.setdefault("IMAGE_EXTENSIONS", test_properties.archive_common.IMAGE_EXTENSIONS)
    if name == "create_snapshot":
        scope.update(shutil=shutil, sanitize_file=test_properties.export_policy.sanitize_file)
    if name == "assert_public":
        patterns = [n for n in tree.body if isinstance(n, ast.Assign)
                    and n.targets[0].id in {"_DRIVE", "_UNIX", "_SECRET", "_URL"}]
        exec(compile(ast.Module(body=patterns, type_ignores=[]), path, "exec"), scope)
        scope["_private_url"] = historical_function(commit, module, "_private_url", fixed=fixed)
    if commit in ("7e3e036", "dab6540"):
        scope["DOWNLOAD_MAX_TOTAL_ATTEMPTS"] = 25
    helpers = [n for n in tree.body if isinstance(n, ast.FunctionDef)
               and n.name in ("_retry_after_seconds", "_parse_content_range_total", "_github_token")
               and name in ("download_file", "fetch_json_with_retry")]
    if commit == "6d902b1" and name == "update_repo_metadata":
        helpers.extend(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "recompute_index_stats")
    if name == "prepare_polished":
        # Replay the document schema and the renderer together, without using the video reader.
        helpers.extend(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name != name)
    if name in ("build_catalogs_and_stats", "build_catalog_and_stats"):
        scope.update(make_source_url=test_properties.archive_common.make_source_url,
                     DATE_PREFIX_RE=test_properties.archive_common.DATE_PREFIX_RE)
        helpers.extend(n for n in tree.body if isinstance(n, ast.FunctionDef)
                       and n.name in ("clean_preview", "normalize_transcript_rel_path", "extract_upload_date"))
    exec(compile(ast.Module(body=[*helpers, node], type_ignores=[]), f"{revision}:{path}", "exec"), scope)
    if name in {"publish_packages", "restore_single_release", "detect_polished_delta", "resolve_latest_tags_by_module"}:
        # Bind test stubs and injected failures at call time.
        fn = FunctionType(scope[name].__code__, vars(module), name, scope[name].__defaults__)
        fn.__kwdefaults__ = scope[name].__kwdefaults__
        return fn
    return scope[name]


def compare_archive_schema():
    """Preserve the exact source SQL, including the order of columns and indexes."""
    for module in (test_properties.package_archive, test_properties.package_delta):
        path = Path(module.__file__).name
        source = subprocess.check_output(["git", "show", f"5d927cd:scripts/{path}"], cwd=ROOT).decode()
        assignment = next(n for n in ast.parse(source).body
                          if isinstance(n, ast.AnnAssign) and n.target.id == "BILIYT_DDL")
        original = ast.literal_eval(assignment.value)
        excluded = [sql for sql in original if sql.strip().startswith("CREATE TABLE IF NOT EXISTS sync_runs (")]
        expected = tuple(sql for sql in original if sql not in excluded)
        if len(excluded) != 1 or module.BILIYT_DDL != expected:
            raise AssertionError(f"{path}: public schema differs from baseline")
        print(f"{path}: {len(expected)} public SQL statements matched baseline")


def compare_archive_classification():
    archive = test_properties.package_archive
    delta = test_properties.package_delta
    old_base = historical_function("5d927cd", archive, "classify_group_files")
    old_delta = historical_function("5d927cd", delta, "classify_archive_file")

    def classify(fn, *args):
        try:
            return fn(*args)
        except (RuntimeError, ValueError) as exc:
            return type(exc), str(exc)

    for group in test_properties.archive_common.ALLOWED_GROUPS:
        for folder in ("", "profile/", "articles/1/", "dynamics/2/", "comments/", "articles/1/images/",
                       "comments/sub/", "unknown/", "dynamics/n/images/"):
            for name in ("a.info.json", "b.comments.json", "c.comments.md", "article.md", "article.json",
                         "dynamic.json", "comments.md", "comments.json", "a.SRT", "1.JpG", "intro.txt",
                         "dynamic.md", ".md", ".json", "a.COMMENTS.JSON", "b.Info.Json"):
                rel = folder + name
                for old, current, value in (
                    (old_base, archive.classify_group_files, {rel: Path(rel)}),
                    (old_delta, delta.classify_archive_file, rel),
                ):
                    if classify(old, group, value) != classify(current, group, value):
                        raise AssertionError((group, rel, old.__name__))


def compare_polished_inputs():
    import csv
    import polished_export as current

    old = historical_function("5d927cd", current, "load_video_catalog_map")
    for name in ("_public_metadata", "make_source_url", "canonical_video_id", "clean_heading_title"):
        old.__globals__[name] = historical_function("5d927cd", current, name)
    groups = test_properties.archive_common.ALLOWED_GROUPS
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "catalog").mkdir()
        for video, asr in ((False, False), (True, False), (False, True), (True, True)):
            for group in groups:
                for prefix, enabled in (("videos", video), ("asr", asr)):
                    path = root / "catalog" / f"{prefix}_{group}.csv"
                    path.unlink(missing_ok=True)
                    if not enabled:
                        continue
                    with path.open("w", encoding="utf-8", newline="") as f:
                        writer = csv.writer(f)
                        writer.writerow(["video_id", "title", "upload_date", "duration_sec", "source_url"])
                        writer.writerow(["", "empty", "", "", ""])
                        writer.writerow(["BV1_p2", "earlier [BV1]", "2020-01-01", "", ""])
                        writer.writerow(["BV1_p1", "later", "2021-01-02T12:10", 2.25, "https://example.org"])
                        writer.writerow(["yt-id", '  {"cookie":"remove","title":"safe"}', "", "0", ""])
                        if prefix == "asr":
                            writer.writerow(["BV1_p3", "last", "2019-10-03", 0.25, ""])
                            writer.writerow(["BV2_p1", "original", "", "", ""])
                            writer.writerow(["BV2_p2", "replacement", "2000-01-01", 1.5, ""])
                    shutil.copyfile(path, path.with_suffix(".txt"))
            expected = old(root, groups)
            if expected != current.load_video_catalog_map(root, groups):
                raise AssertionError((video, asr, "catalog metadata"))
            if video and asr and expected != current.load_video_catalog_map(root, groups, suffix=".txt"):
                raise AssertionError("frozen catalog metadata")


def compare_baseline_catalogs():
    """Check the former CSV headers, values and stats, including legacy stats fallback."""
    groups = test_properties.archive_common.ALLOWED_GROUPS
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        db = root / "sample.db"
        with closing(sqlite3.connect(db)) as conn, conn:
            for ddl in test_properties.package_archive.BILIYT_DDL:
                conn.execute(ddl)
            conn.execute("CREATE TABLE media_items (" + ",".join(
                f'"{k}" {v}' for k, v in test_properties.export_policy.ASR_COLUMNS.items()) + ")")
        stats = root / "catalog/stats.json"
        stats.parent.mkdir()
        polished = []
        for populated in (False, True):
            if populated:
                with closing(sqlite3.connect(db)) as conn, conn:
                    for group in groups:
                        for i, date in enumerate((None, "unknown", "2026-01-05", "2026-01-05")):
                            text = "a\tb\n" * (i * 30)
                            images = [None, "bad", "[]", "[1,2]"][i]
                            vid = f"BV10_p{i}"
                            conn.execute("""INSERT INTO videos(target_id,platform,video_id,aid,upload_date,
                                title,duration,like_count,archived_at,updated_at) VALUES (?,?,?,?,?,?,?,?,1,1)""",
                                (group, "test", vid, str(i), date, text, i * 1.25, 0))
                            conn.execute("""INSERT INTO dynamics(target_id,dynamic_id,published_at,images_json,
                                text_content,archived_at) VALUES (?,?,?,?,?,1)""", (group, str(i), date, images, text))
                            conn.execute("""INSERT INTO articles(target_id,cv_id,published_at,images_json,
                                summary,archived_at) VALUES (?,?,?,?,?,1)""", (group, str(i), date, images, text))
                            conn.execute("INSERT INTO media_items(source_group,video_id,title) VALUES (?,?,?)",
                                         (group, vid, text))
                            polished.insert(0, dict(source_group=group, video_id=vid, title=text,
                                upload_date=date, polished_md_path=f"{group}/{i // 2}.md", part_count=i,
                                duration_sec=None if not i else i * 1.234, model_id="a" if i else None,
                                status="completed" if i else "failed", input_chars=str(i + 1),
                                output_chars=i + 2, output_bytes=3 * i))
                            for kind in ("video", "dynamic", "article"):
                                conn.execute("""INSERT INTO comments(target_id,carrier_kind,oid,rtype,rpid,fetched_at)
                                                VALUES (?,?,?,1,'1',1)""", (group, kind, str(i)))
            for previous in (None, "bad", '{"latest_tag":"legacy","creator":{"name":"sample"},"delta_tags":{"archive":["a"]}}'):
                if previous is not None:
                    stats.write_text(previous, encoding="utf8")
                for module, name, args in (
                    (test_properties.package_archive, "build_catalogs_and_stats", (db, groups, {}, {}, "archive")),
                    (test_properties.package_asr, "build_catalog_and_stats", (db, root, groups, "asr")),
                    (test_properties.release_metadata, "build_stats_and_catalogs", (polished, {}, groups, "polished", root)),
                ):
                    if previous is None:
                        stats.unlink(missing_ok=True)
                    with patch.object(module, "REPO_ROOT", root):
                        old = historical_function("5d927cd", module, name)
                        expected = old(*args)
                        actual = getattr(module, name)(*args)
                        for result in (expected, actual):
                            result[1].pop("updated_at_utc")
                        if expected != actual:
                            raise AssertionError((name, populated, previous, expected, actual))


def compare_merged_archive():
    module = test_properties.package_archive
    old = historical_function("5d927cd", module, "build_merged_sanitized_db")
    groups = list(test_properties.archive_common.ALLOWED_GROUPS)
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        history, live = root / "history.db", root / "live.db"
        for source in (history, live):
            with closing(sqlite3.connect(source)) as db, db:
                for ddl in module.BILIYT_DDL:
                    db.execute(ddl)
                for group in groups:
                    for i in (range(4) if source == history else (1, 2, 3, 4)):
                        db.execute("""INSERT INTO videos(target_id,platform,video_id,aid,title,upload_date,
                            subtitle_text,archived_at,updated_at) VALUES (?,'test',?,?,?,'unknown','字幕内容',1,1)""",
                            (group, f"BV{i}", str(i), source.stem))
                        db.execute("""INSERT INTO dynamics(target_id,dynamic_id,comment_oid,text_content,archived_at)
                            VALUES (?,?,?,?,1)""", (group, str(i), f"oid{i}", "文本" * 101))
                        db.execute("""INSERT INTO articles(target_id,cv_id,title,markdown_content,archived_at)
                            VALUES (?,?,'标题','内容',1)""", (group, str(i)))
                        if source == live and i == 2:
                            continue
                        for kind in ("video", "dynamic", "article"):
                            oid = f"oid{i}" if kind == "dynamic" else str(i)
                            db.execute("""INSERT INTO comments(target_id,carrier_kind,oid,rtype,rpid,content,fetched_at)
                                VALUES (?,?,?,1,?,'讨论内容',1)""", (group, kind, oid, source.stem))
        files = {groups[0]: {"2022-01-01 - 测试 [BV1_p2].md": root / "a.md"}}
        missing = root / "missing.db"
        for selected in (groups, groups[:1], groups[1:]):
            for current, prior in ((live, history), (missing, history), (live, missing)):
                results = []
                for fn in (old, module.build_merged_sanitized_db):
                    path = root / "merged.db"
                    totals = fn(current, prior, path, selected, files)
                    results.append((totals, test_properties.compare.database(path)))
                if results[0] != results[1]:
                    raise AssertionError((selected, current.name, prior.name))


def compare_delta_notes():
    """Run the old and current note blocks with identical sizes and release metadata."""
    module = test_properties.package_delta
    old = subprocess.check_output(["git", "show", "5d927cd:scripts/package_delta.py"], cwd=ROOT).decode()
    current = Path(module.__file__).read_text("utf8")

    def block(source, stream):
        node = next(n for n in ast.parse(source).body if getattr(n, "name", "") == f"package_{stream}_delta")
        lines = source.splitlines()
        first = "total_hours =" if stream == "asr" else ("light_b =" if source is old else "title =")
        start = next(i for i, n in enumerate(node.body) if lines[n.lineno - 1].strip().startswith(first))
        end = next(i for i, n in enumerate(node.body[start:], start)
                   if "RELEASE_NOTES.md" in lines[n.lineno - 1] or "write_delta_notes(" in lines[n.lineno - 1])
        return compile(ast.Module(body=node.body[start:end+1], type_ignores=[]), "delta notes", "exec")

    with tempfile.TemporaryDirectory() as td:
        out = Path(td)
        for stream in ("asr", "archive"):
            blocks = [block(source, stream) for source in (old, current)]
            for path in (ROOT / "manifests").glob(stream + "-delta*/MANIFEST.json"):
                manifest = json.loads(path.read_bytes())
                dates = manifest["date_range"]
                group = "bili_23191782"
                items = [dict(group=g, video_id=v, title="标题", duration_sec=120.51, upload_date=dates["start"])
                         for g, v in [(group, "BV1_p2"), ("yt_wujixuanshi", "abcdefghijk")]]
                counts = dict(videos=3, dynamics=1, articles=2, comments=1001, search_fts=1010)
                versions = []
                for code in blocks:
                    scope = dict(vars(module), out_dir=out, repo=manifest["repo"], tag=manifest["tag"],
                                 base_tag=manifest["base_tag"], manifest=manifest, assets=manifest["assets"],
                                 items=items, db_counts=counts, date_start=dates["start"], date_end=dates["end"])
                    exec(code, scope)
                    notes = out / "RELEASE_NOTES.md"
                    versions.append(notes.read_bytes())
                    notes.unlink()
                if versions[0] != versions[1]:
                    raise AssertionError(f"Delta notes differ for {path.parent.name}")


def compare_baseline_notes():
    stats = json.loads((ROOT / "catalog/stats.json").read_bytes())
    for stream in ("asr", "archive", "polished"):
        module = getattr(test_properties, "package_" + stream)
        old = historical_function("5d927cd", module, "render_release_notes")
        variants = [None, stats]
        for group in test_properties.archive_common.ALLOWED_GROUPS:
            row = dict(stats["modules"][stream]["groups"][group])
            if stream == "asr":
                row["shared_output_paths"] = True
            variants.append({"modules": {stream: {"groups": {group: row}}}})
        for path in (ROOT / "manifests").glob(stream + "-base*/MANIFEST.json"):
            manifest = json.loads(path.read_bytes())
            for tag in (manifest["tag"], "custom-label"):
                for variant in variants:
                    args = (tag, manifest, variant)
                    if old(*args) != module.render_release_notes(*args):
                        raise AssertionError(f"Release notes differ for {path.parent.name}, {tag}")


def compare_baseline_options():
    """Check generated notes against their own asset sizes and compare catalog and payload semantics."""
    c = test_properties.compare
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        c.seed(root, ["BV10", "BV11"], [], 3)
        transcripts = root / "asr/data/transcripts" / c.GROUP
        (transcripts / "nested").mkdir()
        for i in range(2):
            (transcripts / f"nested/{i}.TXT").write_bytes(b"a" * 600000)
        (transcripts / "extra.json").write_bytes(b'{"cookie":"private","text":1}')
        with closing(sqlite3.connect(root / "asr/data/pipeline.db")) as db, db:
            db.execute("UPDATE media_items SET json_path='extra.json', "
                       "txt_path=(SELECT txt_path FROM media_items WHERE video_id='BV10')")
        folder = root / "archive/downloads/bilibili" / c.GROUP
        (folder / "dynamics/2024-02-01 - example").mkdir(parents=True)
        for name in ("1 [BV10_p1].srt", "2 [BV10_p2].SRT", "3.srt"):
            (folder / name).write_bytes(b"sub")
        c.checkout(root / "before")
        shutil.copytree(ROOT / "scripts", root / "after/scripts", ignore=shutil.ignore_patterns("__pycache__"))
        options = [("asr", flags) for flags in ([], ["--no-json"], ["--no-db"], ["--no-db", "--no-json"])]
        options.extend([("archive", ["--videos-root", root / "empty"]), ("polished", []), ("polished", ["--no-db"])])
        for i, (stream, flags) in enumerate(options):
            results = []
            module = getattr(test_properties, "package_" + stream)
            render = historical_function(c.BASE, module, "render_release_notes")
            for attempt, version in enumerate(("before", "before", "after")):
                out = root / version / f"{i}-{attempt}"
                c.run(root / version, stream, "package", "--tag", "auto", c.FLAGS[stream], root / stream,
                      "--out-dir", out, "--max-part-raw-mb", "1", "--update-repo-metadata", *flags)
                results.append({**c.artifacts(out), **c.staged_metadata(out, stream)})
                manifest = json.loads((out / "MANIFEST.json").read_bytes())
                stats = json.loads((out / "metadata/catalog/stats.json").read_bytes())
                if render(manifest["tag"], manifest, stats) != (out / "RELEASE_NOTES.md").read_text("utf8"):
                    raise AssertionError((stream, flags, version, "release notes"))
            reference, repeat, candidate = results
            c.compare(reference, repeat)
            c.compare(reference, candidate)
            if stream == "asr" and not flags:
                name = next(k for k in repeat if k.endswith(".txt") and "/data/transcripts/" in k)
                del repeat[name]
                try:
                    c.compare(reference, repeat)
                except AssertionError as error:
                    if name not in str(error):
                        raise
                else:
                    raise AssertionError("Missing transcript escaped comparison")


def compare_publish_configuration():
    """Replay both files changed by 70b5389, then check the current equivalents."""
    module = test_publish_git
    for fixed in (False, True, None):
        revision = {False: "70b5389^", True: "70b5389", None: "candidate"}[fixed]
        with tempfile.TemporaryDirectory() as td:
            unit = Path(td) / module.UNIT.name
            if fixed is None:
                origin = service = nullcontext()
            else:
                unit.write_bytes(subprocess.check_output(
                    ["git", "show", f"{revision}:systemd/{unit.name}"], cwd=ROOT))
                service = patch.object(module, "UNIT", unit)
                check = historical_function("70b5389", module.ps, "PublishBackend.ensure_clean", fixed=fixed)
                origin = patch.object(module.ps.PublishBackend, "ensure_clean_main", check)
            with origin, service:
                for case, reason in (
                    (module.ServiceEnvironment("test_unset_caller_home_uses_service_home"),
                     "missing explicit service HOME"),
                    (module.PublishGit("test_configured_origin_survives_git_rewrites"),
                     "Git origin does not match"),
                ):
                    result = unittest.TestResult()
                    case.run(result)
                    failures = result.failures + result.errors
                    expected = (1 if isinstance(case, module.ServiceEnvironment) else 6) if fixed is False else 0
                    if len(failures) != expected or any(reason not in msg for _, msg in failures):
                        raise AssertionError((revision, case.id(), failures))
    for path in ("systemd/weimingzi-publish.service", "scripts/publish_state.py"):
        print(f"70b5389^:{path} reproduced / candidate passed: configuration")


def verify_mutation(label, case, test, mutation, expected, reason):
    for mutant in (True, False):
        with mutation if mutant else nullcontext():
            result = unittest.TestResult()
            case(test).run(result)
        failures = result.errors + result.failures
        if len(failures) != (expected if mutant else 0) or any(reason not in msg for _, msg in failures):
            raise AssertionError(failures)
    print(f"{label}-mutant reproduced / candidate passed: {test}")


def compare_remote_descendant():
    """Replay the missing delivery check without relying on obsolete journal formats."""
    test = "test_remote_descendant_still_protects_dirty_metadata"
    missing = patch.object(test_publish_git.ps.PublishBackend, "remote_contains", return_value=False)
    verify_mutation("remote-descendant", test_publish_git.PublishGit, test, missing, 1, "git push origin")


def compare_comment_cache_json():
    cache = test_properties.package_delta.CommentCache
    skip = cache.skip

    def canonical(self, key, columns, rows):
        # Equivalent JSON can have distinct Markdown bytes.
        i = columns.index("content")
        rows = [r[:i] + (test_properties.entity_index.stable_content(r[i]),) + r[i+1:] for r in rows]
        return skip(self, key, columns, rows)

    verify_mutation("canonical-cache", test_properties.Properties,
                    "test_comment_cache_distinguishes_raw_json_from_surrogate_ids",
                    patch.object(cache, "skip", canonical), 3, "cache missed Markdown change")


def compare_comment_creator_filter():
    """Replay the cached query that hid aliases already copied into the public table."""
    module = test_properties.package_delta
    original = module.comment_keys
    source = inspect.getsource(original)
    query = 'cursor.execute("SELECT DISTINCT target_id,carrier_kind,oid FROM comments")'
    if source.count(query) != 1:
        raise AssertionError("Review cached comment selection mutation")
    legacy = query[:-2] + ' WHERE target_id IN (?,?)", ALLOWED_GROUPS)'
    scope = dict(vars(test_properties.entity_index))
    exec(compile(source.replace(query, legacy), "comment-filter-mutant", "exec"), scope)

    detect = module.detect_threads

    def filtered(db, files, root, previous, cache, *args):
        with patch.object(module, "comment_keys", scope["comment_keys"]) if cache else nullcontext():
            return detect(db, files, root, previous, cache, *args)

    test = "test_sql_only_comment_creators_require_binary_identity"
    verify_mutation("comment-filter", test_properties.Properties, test,
                    patch.object(module, "detect_threads", filtered), 4, "ValueError not raised")


def adapt_release(lookup):
    # The old API returned the REST field directly. Preserve lookup and pagination.
    def get_release(backend, tag):
        result = lookup(backend, tag)
        return None if result is None else {"isDraft": result["draft"], "assets": result["assets"]}
    return get_release


def main():
    verify_mutation("nested-stage", test_properties.Properties, "test_staging_never_nests_inside_another_package",
                    patch.object(test_properties.archive_common, "_check_stage_parents", return_value=None),
                    8, "FileExistsError not raised")
    compare_comment_cache_json()
    compare_comment_creator_filter()
    compare_remote_descendant()
    compare_publish_configuration()
    compare_baseline_options()
    compare_polished_inputs()
    compare_delta_notes()
    compare_archive_schema()
    compare_merged_archive()
    compare_baseline_catalogs()
    compare_archive_classification()
    compare_baseline_notes()
    for commit, module, name, case, test, expected in CASES:
        if test == "test_generated_creator_columns_are_checked" and sqlite3.sqlite_version_info < (3, 31):
            print("Generated columns unavailable on this SQLite version")
            continue
        previous = historical_function(commit, module, name)
        fixed = (historical_function(commit, module, name, fixed=True)
                 if commit != "5d927cd" and name != "bootstrap_indexes" else None)
        origin = previous.__code__.co_filename
        if commit == "69d56a4":
            name = "PublishBackend.get_release"
            previous, fixed = adapt_release(previous), adapt_release(fixed)
        log = io.StringIO()
        runner = unittest.TextTestRunner(stream=log)
        if "." in name:
            cls, name = name.split(".")
            module = getattr(module, cls)
        def dependency(fixed=False):
            if name != "detect_polished_delta":
                return nullcontext()
            # New record_changed also checks SQL fields, which would mask the old path bug.
            index = test_properties.entity_index
            return patch.multiple(module, create=True, content_digest=index.content_digest,
                                  record_changed=historical_function(commit, index, "record_changed", fixed=fixed),
                                  polished_public_row=index.polished_public_row)

        # The historical backend slices the original list of upload paths.
        legacy_cleanup = (patch.multiple(module, shutil=shutil, create=True,
                                         _verify_package=historical_function(commit, module, "_verify_package"))
                          if name == "publish_packages" else nullcontext())
        legacy_git = (patch.object(module.PublishBackend, "commit_and_push",
                                   historical_function(commit, module, "PublishBackend.commit_and_push"), create=True)
                      if case is test_publish_git.PublishGit else nullcontext())
        with patch.object(module, name, previous), dependency(), legacy_cleanup, legacy_git:
            result = runner.run(case(test))
        failures = result.errors + result.failures
        reasons = (expected,) if isinstance(expected, str) else expected
        if not failures or any(not any(reason in msg for reason in reasons) for _, msg in failures):
            raise AssertionError(log.getvalue())
        if fixed:
            with patch.object(module, name, fixed), dependency(True):
                if not runner.run(case(test)).wasSuccessful():
                    raise AssertionError(log.getvalue())
            print(f"{commit} original fix passed: {test}")
        if not runner.run(case(test)).wasSuccessful():
            raise AssertionError(log.getvalue())
        print(f"{origin} reproduced / candidate passed: {test}")


if __name__ == "__main__":
    main()
