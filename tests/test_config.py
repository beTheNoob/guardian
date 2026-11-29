import pytest

from guardian.config import DEFAULT_PROTECTED_PATHS, RepoConfig, Settings


def test_settings_from_env_defaults_and_overrides():
    s = Settings.from_env({"GUARDIAN_LLM_API_KEY": "k", "GUARDIAN_MAX_STEPS": "7", "GUARDIAN_SANDBOX": "local"})
    assert s.llm.api_key == "k" and s.budget.max_steps == 7 and s.sandbox == "local"
    assert s.llm.model == "gemini-3.8-flash" and s.github_token is None
    assert s.secrets() == ["k"]


def test_settings_reject_bad_values():
    with pytest.raises(ValueError, match="GUARDIAN_MAX_STEPS"):
        Settings.from_env({"GUARDIAN_MAX_STEPS": "many"})
    with pytest.raises(ValueError, match="GUARDIAN_SANDBOX"):
        Settings.from_env({"GUARDIAN_SANDBOX": "vm"})


def test_output_token_cap_is_optional_and_validated():
    assert Settings.from_env({}).llm.max_output_tokens is None
    assert Settings.from_env({"GUARDIAN_LLM_MAX_OUTPUT_TOKENS": ""}).llm.max_output_tokens is None
    assert Settings.from_env({"GUARDIAN_LLM_MAX_OUTPUT_TOKENS": "900"}).llm.max_output_tokens == 900
    for bad in ("0", "-5", "1.5", "lots"):
        with pytest.raises(ValueError, match="GUARDIAN_LLM_MAX_OUTPUT_TOKENS"):
            Settings.from_env({"GUARDIAN_LLM_MAX_OUTPUT_TOKENS": bad})


def test_settings_ignore_the_generic_github_token():
    assert Settings.from_env({"GITHUB_TOKEN": "ambient"}).github_token is None


def test_repo_config(tmp_path):
    assert RepoConfig.load(tmp_path) == RepoConfig()
    (tmp_path / ".guardian.toml").write_text('test_command = "make test"\nextra_protected_paths = ["db/**"]\n')
    cfg = RepoConfig.load(tmp_path)
    assert cfg.test_command == "make test"
    assert cfg.protected_paths == DEFAULT_PROTECTED_PATHS + ("db/**",)
    (tmp_path / ".guardian.toml").write_text('allow_test_edits = true\n')
    with pytest.raises(ValueError, match="unknown keys"):
        RepoConfig.load(tmp_path)


def test_repository_config_can_add_protection_but_not_remove_it(tmp_path):
    from guardian.config import DEFAULT_PROTECTED_PATHS, MAX_DIFF_CEILING, MAX_FILES_CEILING, RepoConfig

    (tmp_path / ".guardian.toml").write_text(
        'protected_paths = ["docs/**"]\nmax_files_changed = 9999\nmax_diff_lines = 999999\n')
    cfg = RepoConfig.load(tmp_path)
    assert set(DEFAULT_PROTECTED_PATHS) <= set(cfg.protected_paths) and "docs/**" in cfg.protected_paths
    assert cfg.max_files_changed == MAX_FILES_CEILING and cfg.max_diff_lines == MAX_DIFF_CEILING


def test_fallback_model_settings(tmp_path):
    from guardian.config import Settings

    base = {"GUARDIAN_HOME": str(tmp_path), "GUARDIAN_LLM_API_KEY": "key-primary-123"}
    assert Settings.from_env(base).llm_fallback is None
    same = Settings.from_env({**base, "GUARDIAN_FALLBACK_LLM_MODEL": "other-model"})
    assert same.llm_fallback.model == "other-model" and same.llm_fallback.api_key == "key-primary-123"
    other = Settings.from_env({**base, "GUARDIAN_FALLBACK_LLM_MODEL": "m", "GUARDIAN_FALLBACK_LLM_API_KEY": "key-second-456",
                               "GUARDIAN_FALLBACK_LLM_BASE_URL": "https://example.test/v1", "GUARDIAN_REVERT_FALLBACK": "0"})
    assert other.llm_fallback.base_url == "https://example.test/v1" and "key-second-456" in other.secrets()
    assert other.revert_fallback is False


# --- stage 8: the cost limit is never silently off -------------------------------------------------

def test_hosted_model_without_prices_is_charged_the_estimate():
    from guardian.config import ESTIMATED_PRICE_IN_PER_MTOK, ESTIMATED_PRICE_OUT_PER_MTOK, Settings

    s = Settings.from_env({"GUARDIAN_LLM_BASE_URL": "https://api.groq.com/openai/v1", "GUARDIAN_LLM_MODEL": "m"})
    assert (s.llm.price_in_per_mtok, s.llm.price_out_per_mtok) == (ESTIMATED_PRICE_IN_PER_MTOK,
                                                                   ESTIMATED_PRICE_OUT_PER_MTOK)
    assert s.llm.price_source == "estimate"


def test_local_model_is_free_and_configured_prices_win():
    from guardian.config import Settings

    local = Settings.from_env({"GUARDIAN_LLM_BASE_URL": "http://localhost:11434/v1"})
    assert (local.llm.price_in_per_mtok, local.llm.price_out_per_mtok, local.llm.price_source) == (0, 0, "local")
    free_tier = Settings.from_env({"GUARDIAN_PRICE_IN_PER_MTOK": "0", "GUARDIAN_PRICE_OUT_PER_MTOK": "0"})
    assert (free_tier.llm.price_in_per_mtok, free_tier.llm.price_source) == (0, "configured")
    half = Settings.from_env({"GUARDIAN_PRICE_IN_PER_MTOK": "0.5"})
    assert half.llm.price_in_per_mtok == 0.5 and half.llm.price_out_per_mtok == 15.0
    assert half.llm.price_source == "configured+estimate"


def test_negative_price_is_refused():
    import pytest

    from guardian.config import Settings

    with pytest.raises(ValueError):
        Settings.from_env({"GUARDIAN_PRICE_IN_PER_MTOK": "-1"})


def test_fallback_on_another_endpoint_gets_that_endpoints_defaults():
    from guardian.config import Settings

    s = Settings.from_env({"GUARDIAN_PRICE_IN_PER_MTOK": "1", "GUARDIAN_PRICE_OUT_PER_MTOK": "2",
                           "GUARDIAN_FALLBACK_LLM_MODEL": "small", "GUARDIAN_FALLBACK_LLM_BASE_URL": "http://127.0.0.1:11434/v1"})
    assert s.llm_fallback.price_source == "local" and s.llm_fallback.price_in_per_mtok == 0
    same = Settings.from_env({"GUARDIAN_PRICE_IN_PER_MTOK": "1", "GUARDIAN_PRICE_OUT_PER_MTOK": "2",
                              "GUARDIAN_FALLBACK_LLM_MODEL": "other"})
    assert (same.llm_fallback.price_in_per_mtok, same.llm_fallback.price_out_per_mtok) == (1, 2)


def test_estimated_cost_stops_a_runaway_run():
    """With no price set, a hosted model that burns tokens hits the $ limit, not just the token limit."""
    from guardian.config import ESTIMATED_PRICE_IN_PER_MTOK
    from guardian.doctor import BudgetExceeded, Meter
    from guardian.llm import LLMResponse
    import pytest

    meter = Meter(max_steps=100, max_tokens=10_000_000, max_cost_usd=0.10, max_wall_s=900,
                  price_in=ESTIMATED_PRICE_IN_PER_MTOK, price_out=15.0)
    with pytest.raises(BudgetExceeded):
        for _ in range(20):
            meter.add(LLMResponse(content="", tool_calls=[], input_tokens=20_000, output_tokens=500))
            meter.check()


def test_empty_values_fall_back_to_the_defaults():
    # the GitHub Action passes unset repository variables as empty strings
    s = Settings.from_env({"GUARDIAN_LLM_BASE_URL": "", "GUARDIAN_LLM_MODEL": "", "GUARDIAN_HOME": "",
                           "GUARDIAN_SANDBOX": "", "GUARDIAN_SANDBOX_IMAGE": "", "GUARDIAN_FALLBACK_LLM_MODEL": "b",
                           "GUARDIAN_FALLBACK_LLM_BASE_URL": ""})
    default = Settings.from_env({"GUARDIAN_FALLBACK_LLM_MODEL": "b"})
    assert s.llm.base_url == default.llm.base_url and s.llm.base_url.startswith("https://")
    assert s.llm.model == default.llm.model and s.home == default.home
    assert s.sandbox == "docker" and s.sandbox_image == default.sandbox_image
    assert s.llm_fallback.base_url == default.llm_fallback.base_url
