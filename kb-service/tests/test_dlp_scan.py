from kb.dlp_scan import scan


def test_aws_access_key_is_critical():
    findings = scan("aws_key=AKIAABCDEFGHIJKLMNOP")
    assert any(f.check == "sensitive_data" and "aws_access_key" in f.detail for f in findings)
    assert findings[0].severity.value == "critical"


def test_gcp_api_key_detected():
    findings = scan("key=AIzaSyD-9tSrke72PouQMnMX-a7eZSW0jkFMBWY")
    assert any("gcp_api_key" in f.detail for f in findings)


def test_gcp_service_account_json_detected():
    text = '{"type": "service_account", "project_id": "x"}'
    findings = scan(text)
    assert any("gcp_service_account_key" in f.detail for f in findings)


def test_azure_storage_connection_string_detected():
    text = "DefaultEndpointsProtocol=https;AccountName=x;AccountKey=abcdEFGH1234567890abcdEFGH1234567890==;"
    findings = scan(text)
    assert any("azure_storage_connection_string" in f.detail for f in findings)


def test_github_token_detected():
    findings = scan("token: ghp_" + "a" * 36)
    assert any("github_token" in f.detail for f in findings)


def test_slack_token_detected():
    findings = scan("xoxb-1234567890-abcdefghij")
    assert any("slack_token" in f.detail for f in findings)


def test_jwt_detected():
    fake_jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dQw4w9WgXcQ"
    findings = scan(fake_jwt)
    assert any(f.check == "sensitive_data" and "jwt" in f.detail for f in findings)


def test_bearer_token_header_detected():
    findings = scan("Authorization: Bearer abc123.def456-ghi789_jkl")
    assert any("bearer_token" in f.detail for f in findings)


def test_private_key_block_still_detected():
    findings = scan("-----BEGIN PRIVATE KEY-----\nMIIBogI...\n-----END PRIVATE KEY-----")
    assert any("private_key_block" in f.detail for f in findings)


def test_valid_credit_card_number_detected():
    findings = scan("card: 4111 1111 1111 1111")  # Luhn-valid test Visa number
    assert any("credit_card" in f.detail for f in findings)


def test_luhn_invalid_digit_run_not_flagged_as_credit_card():
    findings = scan("tracking number 1234 5678 9012 3456")  # same shape, fails Luhn
    assert not any("credit_card" in f.detail for f in findings)


def test_high_entropy_string_detected_when_no_named_pattern_matches():
    findings = scan("secret_token = 'kX9pL2vQmR7tW4nB8jH5cF1aZ6yU3sD0eG'")
    assert any("high-entropy string" in f.detail for f in findings)


def test_ordinary_prose_has_no_findings():
    assert scan("This is a perfectly ordinary sentence about invoices and billing.") == []


def test_empty_text_has_no_findings():
    assert scan("") == []


def test_citation_link_slugs_are_not_flagged_as_secrets():
    # real false positives seen on live Confluence pages (citation links)
    text = (
        "([bitslovers.com](https://www.bitslovers.com/load-testing-aws-k6-locust-guide/?utm_source=chatgpt.com)) "
        "(https://www.reddit.com/r/u_LobsterNext4373/comments/1rv0vm7/how_effective_is_retrievalaugmented_generation/) "
        "(https://medium.com/%40cbhat5407/challenges-of-rag-hallucinations-latency-and-context-size-a2bb815704ae) "
        "([Korvus RAG](https://www.reddit.com/r/LocalLLaMA/comments/1e0s5bf/?utm_source=chatgpt.com))"
    )
    assert scan(text) == []


def test_random_secret_inside_a_url_is_still_flagged():
    path_secret = "https://hooks.example.com/services/T0A1B2C3D/B9Z8Y7X6W/Xk9fQ2mZp8LwR4vT7yB3nC6dH1sJ0aEq"
    query_secret = "https://api.example.com/v1/export?api_key=Xk9fQ2_mZp8LwR4vT7yB3nC6dH1sJ0aE&format=csv"
    aws_style = "secret: wJalrXUtnFEMI/K7MDENG/bPxRfiCYzq81kdQ3"  # '/' inside, one long random run
    for text in (path_secret, query_secret, aws_style):
        assert any("high-entropy" in f.detail for f in scan(text)), text


def test_camelcase_identifiers_and_mixed_case_paths_are_not_secrets():
    # false positives from the external lab review (public engineering pages)
    for text in ("alert ContainerRegistryDBReplicaPoolDegraded fired", "see App-vNext/Polly/wiki/Polly-and-HttpClientFactory",
                 "flag InsecureSkipTLSVerifyBackend", "PatroniLongRunningTransactionDetected"):
        assert scan(text) == [], text


def test_redact_masks_medium_findings_and_keeps_the_prose():
    from kb.dlp_scan import redact
    text = "Call it with Authorization: Bearer abc123.def456-ghi789_jkl and key kX9pL2vQmR7tW4nB8jH5cF1aZ6yU3sD0eG. Retries: 3."
    out = redact(text)
    assert "abc123" not in out and "kX9pL2" not in out and out.endswith("Retries: 3.")
    assert scan(out) == []


def test_millisecond_timestamp_is_not_a_card_number():
    assert scan("master - 0 1426238318243 3 connected 10923-16383") == []
