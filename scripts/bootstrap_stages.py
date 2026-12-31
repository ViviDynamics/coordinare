"""Run an allowlisted bootstrap stage against local fixtures, with no model service."""
from __future__ import annotations

import os
import sys

# Each test starts from a fixture at the boundary of interest. No stage consumes the output of a previous test.
SUITES = {
    'source': ('351_github_inventory', '353_source_payload', '353_inspection', '376_agent_evidence'),
    'scope': ('353_scope_contract', '353_shard_planner', '353_scope_consolidation', '353_scope_reuse'),
    'scope-review': ('353_source_decision_contract', '353_source_decision_flow', '353_scope_revision'),
    'probe': ('353_environment_probes', '353_probe_pipeline', '353_probe_executor', '376_probe_effect_settlement'),
    'author': ('353_executable_pipeline', '376_spine_authored_once',
               '376_bootstrap_reliability::test_divided_author_gets_only_explicit_client_setting_names',
               '376_bootstrap_reliability::test_global_author_sees_the_operational_requirement_past_the_index_cut'),
    'checks': ('353_sharded_executable', '376_mapping_names_unusable_checks', '376_near_duplicate_check',
               '376_bootstrap_reliability::test_broken_inline_checks_are_corrected_in_their_own_phase_and_at_merge',
               '376_bootstrap_reliability::test_valid_quoting_and_guarded_status_reads_remain_admissible'),
    'merge': ('353_merge_duplicates', '376_divided_pipeline', '376_merge_error_ids', '376_delta_merge_correction',
              '376_merge_pinned_pairs',
              '376_bootstrap_reliability::test_divided_merge_preserves_startup_data_and_each_authors_sequence',
              '376_bootstrap_reliability::test_shared_merge_leaves_unrelated_or_ambiguous_commands_in_place',
              '376_bootstrap_reliability::test_shared_merge_never_reorders_a_single_authors_checks_or_ignores_prerequisites',
              '376_bootstrap_reliability::test_shared_merge_keeps_a_dependent_read_with_its_startup_probe',
              '376_bootstrap_reliability::test_shared_merge_leaves_conflicting_service_preferences_for_review'),
    'review': ('353_review_findings_contract', '376_environment_review', '376_review_mapping_facts', '376_response_diagnostics',
               '376_bootstrap_reliability::test_review_surfaces_shared_resets_in_actual_prerequisite_order_without_http_data',
               '376_bootstrap_reliability::test_check_review_flags_ambiguous_load_paths_and_anonymous_volume_cleanup',
               '376_bootstrap_reliability::test_review_compares_explicit_compose_projects_for_the_same_files',
               '376_bootstrap_reliability::test_review_distinguishes_external_runtime_references_from_manifest_providers',
               '376_bootstrap_reliability::test_check_author_and_reviewer_distinguish_lookup_from_provisioning',
               '376_bootstrap_reliability::test_global_review_checks_fresh_container_defaults_for_a_configured_login',
               '376_bootstrap_reliability::test_relative_input_copies_after_changing_directory_reach_install_review_only',
               '376_bootstrap_reliability::test_manifest_references_include_lifecycle_commands_and_exclude_scope_and_activation',
               '376_bootstrap_reliability::test_reviewer_cannot_cite_a_catalog_entry_or_a_partial_delivery',
               '376_bootstrap_reliability::test_outcome_review_requires_mapped_usability_and_each_runtime_need',
               '376_bootstrap_reliability::test_forwarded_client_requires_evidence_of_the_application_connection',
               '376_bootstrap_reliability::test_client_check_uses_outer_port_and_command_overrides',
               '376_bootstrap_reliability::test_only_the_check_with_client_settings_can_prove_reachability',
               '376_bootstrap_reliability::test_declared_client_aliases_resolve_before_review_without_inheriting_host_values',
               '376_bootstrap_reliability::test_an_inline_setting_on_an_unrelated_command_cannot_supply_the_client',
               '376_bootstrap_reliability::test_only_the_literal_client_reading_a_quoted_here_document_is_eligible',
               '376_bootstrap_reliability::test_here_document_body_cannot_supply_shell_client_settings',
               '376_bootstrap_reliability::test_optional_host_mention_does_not_require_a_client_binding',
               '376_bootstrap_reliability::test_compose_version_and_a_database_port_cannot_demonstrate_a_required_image_build',
               '376_bootstrap_reliability::test_login_shell_compose_build_is_eligible_for_the_image_observation_only',
               '376_bootstrap_reliability::test_image_evidence_follows_only_executable_login_shell_commands'),
    'runtime': ('353_runtime_resource_admission', '353_runtime_supervisor', '353_runtime_readiness_order',
                '376_bootstrap_reliability::test_namespace_limit_does_not_turn_a_command_failure_into_a_disk_failure'),
    'install': ('376_bootstrap_execution', '353_installer_checks_fresh_repo', '353_list_order_execution',
                '353_system_packages', '353_runtime_validation_harness', '376_install_reuse',
                '376_install_reuse_activation', '351_environment_runner::test_an_install_step_that_breaks_the_environment_is_named'),
    'activation': ('376_activation_consequence', '376_activation_path_omitted', '376_activation_path_uncreated_named',
                   '351_environment_runner::test_activation_root_expansion_and_optional_failure'),
    'services': ('376_bootstrap_execution', '376_stable_health', '353_residual_service_state',
                 '351_environment_runner::test_service_init_background_health_and_teardown',
                 '351_environment_runner::test_failed_service_health_blocks_checks_but_still_stops'),
    'dependency-repair': ('376_bootstrap_dependency_repair', '376_bootstrap_execution', '353_repair_triage'),
    'verify': ('353_runtime_verifier_context', '353_runtime_acceptance', '351_environment_acceptance_matrix',
               '351_environment_runner::test_clean_verification_executes_required_checks_in_every_scope'),
    'repair': ('353_repair_triage', '376_delta_root_unchanged', '376_native_repair', '376_repeated_refusal_stop',
               '376_retire_guidance',
               '376_bootstrap_reliability::test_draft_protection_covers_full_repair_endpoints_and_keeps_untrusted_text_out_of_feedback',
               '376_bootstrap_reliability::test_schema_correction_keeps_the_valid_service_fix_and_never_admits_an_invalid_draft',
               '376_bootstrap_reliability::test_removing_a_stale_path_cannot_dispose_of_a_service_failure'),
    'trial': ('353_repair_trial', '376_bootstrap_phases::test_native_repair_trial_is_deduplicated_and_cannot_supply_artifacts',
              '376_bootstrap_reliability::test_activation_failure_allows_service_diagnostics_only_after_successful_install'),
    'budget': ('376_effort_ladder', '376_repair_phase_timeout', '353_execution_repair',
               '376_bootstrap_reliability::test_validation_installer_budget_reaches_execution_and_the_profile',
               '376_bootstrap_reliability::test_repair_reserves_reuse_clean_install_and_consumer_separately',
               '376_bootstrap_reliability::test_restart_preserves_author_deadline_and_leaves_executor_its_reserve'),
    'resume': ('376_phase_checkpoint', '376_agent_checkpoint', '376_resume', '353_pending_probe_recovery',
               '376_bootstrap_reliability::test_repair_guard_survives_private_tool_checkpoint'),
    'cleanup': ('353_teardown_evidence', '353_runtime_cleanup_deadline', '353_service_spawn_cancellation'),
    'transport': ('376_agent_configuration', '376_structured_transport', '376_bootstrap_stages'),
}
SUITES['combined'] = tuple(dict.fromkeys((*SUITES['install'], *SUITES['activation'], *SUITES['services'])))


def select(stage: str) -> list[str]:
    if stage == 'all':
        return list(dict.fromkeys(test for name in SUITES for test in select(name)))
    if stage not in SUITES:
        raise ValueError('Unknown bootstrap stage. Use make test-bootstrap STAGE=list.')
    return [f"tests/unit/test_{name}.py{suffix}{case}" for name, suffix, case in
            (target.partition('::') for target in SUITES[stage])]


def main() -> int:
    stage = os.environ.get('STAGE', 'all')
    if stage == 'list':
        sys.stdout.write('Offline stages ' + ' '.join(['all', *SUITES]) + '\n')
        return 0
    try:
        targets = select(stage)
    except ValueError as error:
        sys.stderr.write(str(error) + '\n')
        return 2
    return os.execv(sys.executable, [sys.executable, '-m', 'pytest', '-q', '--tb=short', *targets])


if __name__ == '__main__':
    raise SystemExit(main())
