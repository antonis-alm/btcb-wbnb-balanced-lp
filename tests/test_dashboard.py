import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import importlib.util

import pytest

HAS_DASHBOARD_DEPS = all(
    importlib.util.find_spec(package) is not None for package in ("streamlit", "plotly")
)
requires_dashboard_deps = pytest.mark.skipif(
    not HAS_DASHBOARD_DEPS,
    reason="dashboard optional dependencies are not installed",
)


def dashboard_module():
    from dashboard import ui

    return ui


def load_config():
    return json.loads((Path(__file__).parent.parent / "config.json").read_text())


def test_dashboard_source_declares_lp_template_integration():
    source = (Path(__file__).parent.parent / "dashboard" / "ui.py").read_text()
    compile(source, "dashboard/ui.py", "exec")
    assert "get_uniswap_v3_config" in source
    assert "render_lp_dashboard" in source
    assert 'st.title(_DISPLAY_NAME)' in source


@requires_dashboard_deps
def test_dashboard_imports():
    assert callable(dashboard_module().render_custom_dashboard)


@requires_dashboard_deps
def test_build_lp_config_uses_verified_btcb_wbnb_pool():
    strategy_config = load_config()

    config = dashboard_module().build_lp_config(strategy_config)

    assert config.protocol == "uniswap_v3"
    assert config.chain == "bsc"
    assert config.token0 == "BTCB"
    assert config.token1 == "WBNB"
    assert config.fee_tier == "0.05%"
    assert config.pool_address == "0x28df0835942396b7a1b7ae1cd068728e6ddbbafd"
    assert config.token0_address == "0x7130d2a12b9bcbfae4f2634d864a1ee1ce3ead9c"
    assert config.token1_address == "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c"


@requires_dashboard_deps
def test_render_dashboard_enriches_state_and_renders_template():
    ui = dashboard_module()
    strategy_config = load_config()
    session_state = {
        "position_id": "42",
        "range_lower": "17",
        "range_upper": "23",
        "rebalance_count_30d": 1,
        "pending_rebalance": True,
        "fee_apr": "40",
    }
    columns = [MagicMock() for _ in range(4)]

    with (
        patch.object(ui.st, "title") as title,
        patch.object(ui.st, "columns", return_value=columns) as st_columns,
        patch.object(ui.st, "caption") as caption,
        patch.object(ui, "prepare_lp_session_state", return_value=session_state) as prepare,
        patch.object(ui, "render_lp_dashboard") as render,
    ):
        ui.render_custom_dashboard("deployment-1", strategy_config, MagicMock(), session_state)

    title.assert_called_once_with("BTCB/WBNB Balanced LP")
    assert st_columns.call_count == 3
    prepare.assert_called_once()
    render.assert_called_once()
    render_config = render.call_args.args[3]
    assert render_config.pool_address == strategy_config["pool"]
    assert render_config.token0 == "BTCB"
    assert render_config.token1 == "WBNB"
    metric_labels = [call.args[0] for column in columns for call in column.metric.call_args_list]
    assert {"Live fee APR", "Range width", "Rebalance trigger", "Campaign"}.issubset(metric_labels)
    caption.assert_called_once()
