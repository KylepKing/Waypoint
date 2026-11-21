from pathlib import Path

from backend.pipeline.routers import add_router


def test_a_router_is_merged_into_env_keeping_every_other_line(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text('OPENROUTER_API_KEY=sk-x\nOSRM_ROUTERS={"a": "http://a:5000"}\nLOG_LEVEL=INFO\n')
    assert add_router("b", "http://b:5000", env) == {"a": "http://a:5000", "b": "http://b:5000"}
    lines = env.read_text().splitlines()
    assert lines[:2] == ["OPENROUTER_API_KEY=sk-x", "LOG_LEVEL=INFO"]
    assert lines[2] == 'OSRM_ROUTERS={"a": "http://a:5000", "b": "http://b:5000"}'
