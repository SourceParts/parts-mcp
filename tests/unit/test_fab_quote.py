import asyncio
import json
from unittest.mock import Mock, patch

from fastmcp import FastMCP

from parts_mcp.resources.suppliers import register_supplier_resources
from parts_mcp.tools.manufacturing import register_manufacturing_tools


def call(name="pcb_fab_quote", **kwargs):
    server = Mock()
    tools = {}

    def register(fn):
        tools[fn.__name__] = fn
        return fn

    server.tool.return_value = register
    register_manufacturing_tools(server, local_mode=False)
    return asyncio.run(tools[name](**kwargs))


def test_quote_schema_hides_supplier_identities():
    server = FastMCP("test")
    register_manufacturing_tools(server, local_mode=False)
    tool = asyncio.run(server.get_tool("pcb_fab_quote"))
    public_schema = json.dumps(
        {"description": tool.description, "parameters": tool.parameters}
    ).lower()
    assert "supply_chains" in tool.parameters["properties"]
    assert "vendors" not in tool.parameters["properties"]
    for name in ("jlcpcb", "pcbway", "kingcredie", "jdbpcb", "hqpcb"):
        assert name not in public_schema


def test_component_vendor_resource_uses_numeric_aliases():
    server = Mock()
    resources = {}

    def register(uri):
        def decorator(fn):
            resources[uri] = fn
            return fn
        return decorator

    server.resource.side_effect = register
    register_supplier_resources(server)
    result = asyncio.run(resources["vendors://list"]())
    assert result["vendors"] == ["0", "1", "2", "3"]
    assert "suppliers://list" not in resources


@patch("parts_mcp.tools.manufacturing.get_client")
def test_explicit_live(client):
    api = client.return_value.get_fab_quote
    api.return_value = {
        "data": {"supply_chains": ["Y"], "calculators": [{"supply_chain": "Y", "currency": "CNY"}]}
    }
    result = call(
        layers=8,
        width_mm=50,
        height_mm=50,
        qty=10,
        min_trace_mm=0.1016,
        min_hole_mm=0.2,
        supply_chains=["Y"],
        live=True,
    )
    args = api.call_args.args[0]
    assert args["live"] is True and args["supply_chains"] == ["Y"]
    assert args["min_hole_mm"] == 0.2
    assert result["success"] and result["calculators"][0]["currency"] == "CNY"


@patch("parts_mcp.tools.manufacturing.get_client")
def test_default_and_old_api(client):
    api = client.return_value.get_fab_quote
    api.return_value = {"data": {"quotes": [], "supply_chains": ["X", "Y", "Z"]}}
    assert call()["success"]
    assert "live" not in api.call_args.args[0]
    api.return_value = {"data": {"quotes": [{"vendor": "name"}]}}
    assert not call(supply_chains=["Y"])["success"]
    assert "live" not in api.call_args.args[0]


@patch("parts_mcp.tools.manufacturing.get_client")
def test_explicit_supply_chain_required(client):
    assert not call(live=True)["success"]
    client.assert_not_called()


@patch("parts_mcp.tools.manufacturing.get_client")
def test_batch(client):
    c = client.return_value
    batch = {
        "job_type": "fab_batch",
        "job_id": "fab_batch_1",
        "status": "mixed",
        "total_quantity": 20,
        "paths": [{"supply_chain": "X"}, {"supply_chain": "Y"}],
    }
    c.create_fab_batch.return_value = batch
    c.get_manufacturing_status.return_value = batch
    args = {"project_id": "project", "allocations": {"X": 10, "Y": 10}, "rush": ["X"]}
    assert not call("quote_fabrication", **args)["success"]
    assert call("quote_fabrication", request_key="request1", **args)["total_quantity"] == 20
    assert c.create_fab_batch.call_args.args[0]["allocations"] == args["allocations"]
    assert call("check_manufacturing_status", job_id="fab_batch_1")["paths"] == batch["paths"]
    c.create_fab_order.assert_not_called()
