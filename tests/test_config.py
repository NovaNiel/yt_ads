"""Tests for app.config Settings parsing."""

from __future__ import annotations

from app.config import Settings


def test_competitor_channels_csv_parsing() -> None:
    cfg = Settings(competitor_channels=" @first , @second ,, UC1234567890123456789012 ")
    assert cfg.competitor_channels_list == [
        "@first",
        "@second",
        "UC1234567890123456789012",
    ]


def test_competitor_channels_empty() -> None:
    cfg = Settings(competitor_channels="   ")
    assert cfg.competitor_channels_list == []


def test_prompts_dir_exists() -> None:
    cfg = Settings()
    assert cfg.prompts_dir.is_dir()
    assert (cfg.prompts_dir / "extract_leads.txt").exists()
    assert (cfg.prompts_dir / "qualify_lead.txt").exists()
    assert (cfg.prompts_dir / "pitch_writer.txt").exists()
    assert (cfg.prompts_dir / "followup_writer.txt").exists()
    assert (cfg.prompts_dir / "web_brand_research.txt").exists()
    assert (cfg.prompts_dir / "parse_web_research.txt").exists()
    assert (cfg.prompts_dir / "mediakit_assistant.txt").exists()


def test_web_research_topics_and_portal_scopes_parsing() -> None:
    cfg = Settings(
        web_research_topics=" DevTools , AI SaaS ,, Fintech ",
        portal_default_scopes="overview, invalid_secret, pricing, overview, geography",
    )
    assert cfg.web_research_topics_list == ["DevTools", "AI SaaS", "Fintech"]
    assert cfg.portal_default_scopes_list == ["overview", "pricing", "geography"]

    cfg_invalid = Settings(portal_default_scopes="nonexistent")
    assert cfg_invalid.portal_default_scopes_list == ["overview"]
