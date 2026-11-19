// Keep these log-safe tokens in sync with archive_requests.py FAILURE_CODES.
private let automaticTitleFailureCodes: Set<String> = [
    "archive_address_changed",
    "archive_address_fenced",
    "archive_cancelled",
    "archive_context_bounds",
    "archive_context_capacity",
    "archive_context_overflow",
    "archive_input_capacity",
    "archive_intent_capacity",
    "archive_intent_collision",
    "archive_model_changed",
    "archive_model_failed",
    "archive_model_load_failed",
    "archive_output_capacity",
    "archive_output_invalid_json",
    "archive_output_truncated",
    "archive_permit_changed",
    "archive_publication_guard",
    "archive_requested_source_changed",
    "archive_resident_release_unproven",
    "archive_resource_busy",
    "archive_result_identity",
    "archive_service_closed",
    "archive_source_changed",
    "archive_source_unavailable",
    "archive_system_capacity",
    "archive_template_capacity",
    "archive_template_changed",
    "archive_timeout",
    "archive_timeout_bounds",
    "explicit_report_request_required",
    "invalid_report_cadence",
    "invalid_report_model_schema",
    "invalid_title_output",
    "invalid_title_words",
    "qualified_existing_local_owner_required",
    "report_claim_capacity",
    "report_output_capacity",
    "report_service_closed",
    "report_source_changed",
    "title_output_capacity",
    "title_source_guard_pair_required",
    "unknown_report_template",
]

func automaticTitleFailureReason(_ error: Error) -> String {
    guard case let ScarecrowBridgeClientError.commandFailed(message, code) = error else { return "other" }
    let token: String
    if let code, !code.isEmpty, code != "invalid_command" {
        token = code
    } else {
        token = message
    }
    return automaticTitleFailureCodes.contains(token) ? token : "other"
}
