import base64
import time

import pytest
from aiohttp import web

from aiohttp_nano_pay import (
    MemoryClaimStore, SQLiteClaimStore, Verifier, canonical_account, commitment, commitment_account,
    decode_account, encode_account, encode_payment, nano_pay_middleware, new_order_id, payment, raw_from_xno,
)

BURN = "nano_1111111111111111111111111111111111111111111111111111hifc8npp"
GENESIS = "nano_3t6k35gi95xu6tergt6p69ck76ogmitsa8mnijtpxm9fkcm736xtoncuohr3"
HASH_A = "A1B2C3D4E5F60718293A4B5C6D7E8F90A1B2C3D4E5F60718293A4B5C6D7E8F90"
HASH_B = "0F1E2D3C4B5A69788796A5B4C3D2E1F00F1E2D3C4B5A69788796A5B4C3D2E1F0"
PAY_TO = encode_account(bytes([0x22]) * 32)
PAYER = encode_account(bytes([0x11]) * 32)
PRICE = raw_from_xno("0.001")


def test_account_vectors():
    assert encode_account(bytes(32)) == BURN
    assert decode_account(GENESIS).hex().upper() == "E89208DD038FBB269987689621D52292AE9C35941A7484756ECCED92A65093BA"
    assert canonical_account("xrb_" + GENESIS[5:]) == GENESIS
    for bad in [GENESIS[:-1] + "4", "nano_4" + BURN[6:], "nano_" + "1" * 59, GENESIS.upper(), "", None]:
        assert decode_account(bad) is None


def test_amounts():
    assert raw_from_xno("0.001") == 10**27
    assert raw_from_xno("0.000000000000000000000000000001") == 1
    assert raw_from_xno("1234567890.123456789012345678901234567890") == 1234567890123456789012345678901234567890
    for bad in ["", ".", "0", "-1", "1e3", "1,5", "NaN", "0.0000000000000000000000000000001"]:
        with pytest.raises(ValueError):
            raw_from_xno(bad)


def test_commitment_vectors_shared_with_go_and_js():
    price = "50000000000000000000000000000"
    assert commitment("order-0001", BURN, price).hex() == "86e75a339b908cc926a478c1a0e5eb5dd6fc612c1d3251eb661faa78135c36cf"
    assert commitment_account("order-0001", BURN, price) == "nano_33q9dassq66es6mcay83n5kypqgpzjikr9bkc9ope9xch1borfphgehj4ozj"


class Node:
    def __init__(self):
        self.blocks = {}
        self.up = True
        self.keys = set()

    async def handle(self, request):
        self.keys.add(request.headers.get("X-Api-Key"))
        if not self.up:
            return web.Response(status=502, text="down")
        body = await request.json()
        block = self.blocks.get(body.get("hash"))
        if body.get("action") != "block_info" or block is None:
            return web.json_response({"error": "Block not found"})
        return web.json_response(block)

    def send(self, block_hash, order_id, **over):
        block = {
            "block_account": PAYER, "amount": str(PRICE), "confirmed": "true", "subtype": "send",
            "local_timestamp": str(int(time.time()) - 60),
            "contents": {"type": "state", "representative": commitment_account(order_id, PAY_TO, PRICE),
                         "link_as_account": PAY_TO},
        }
        contents = over.pop("contents", {})
        block.update(over)
        block["contents"].update(contents)
        self.blocks[block_hash] = block


@pytest.fixture(params=["memory", "sqlite"])
async def env(request, tmp_path, aiohttp_client, aiohttp_server):
    node = Node()
    node_app = web.Application()
    node_app.router.add_post("/", node.handle)
    node_srv = await aiohttp_server(node_app)
    claims = MemoryClaimStore() if request.param == "memory" else SQLiteClaimStore(str(tmp_path / "claims.db"))
    served = []

    async def report(req):
        served.append(payment(req))
        return web.json_response({"payer": payment(req).payer})

    async def free(req):
        return web.json_response({"free": True})

    app = web.Application(middlewares=[nano_pay_middleware(
        pay_to=PAY_TO, price="0.001", claims=claims, paths=["/paid"],
        verifier=Verifier(str(node_srv.make_url("/")), headers={"X-Api-Key": "k"}),
    )])
    app.router.add_get("/paid/{rest:.*}", report)
    app.router.add_get("/free", free)
    client = await aiohttp_client(app)
    return client, node, claims, served


async def pay(client, path, order_id, block_hash):
    return await client.get(path, headers={"X-PAYMENT": encode_payment(order_id, block_hash)})


async def test_unpaid_request_gets_nano_requirements(env):
    client, *_ = env
    resp = await client.get("/paid/report")
    assert resp.status == 402
    req = (await resp.json())["accepts"][0]
    assert req == {
        "scheme": "exact", "network": "nano:mainnet", "maxAmountRequired": "1000000000000000000000000000",
        "resource": "/paid/report", "description": "", "mimeType": "application/json", "payTo": PAY_TO,
        "asset": "XNO", "maxTimeoutSeconds": 60, "extra": {"binding": "xno-binding/v1/rep"},
    }
    assert (await client.get("/free")).status == 200


async def test_bound_exact_payment_serves_once_on_any_path(env):
    client, node, claims, served = env
    order = new_order_id()
    node.send(HASH_A, order)
    resp = await pay(client, "/paid/a", order, HASH_A.lower())
    assert resp.status == 200 and await resp.json() == {"payer": PAYER}
    assert resp.headers["X-PAYMENT-RESPONSE"] == HASH_A
    assert (await pay(client, "/paid/a", order, HASH_A)).status == 402
    assert (await pay(client, "/paid/b", order, HASH_A)).status == 402
    assert len(served) == 1 and claims.claimed(HASH_A)
    assert node.keys == {"k"}


@pytest.mark.parametrize("over,presented", [
    ({"amount": str(PRICE + 1)}, "order"),
    ({"amount": str(PRICE - 1)}, "order"),
    ({"contents": {"link_as_account": PAYER}}, "order"),
    ({"contents": {"representative": PAYER}}, "order"),
    ({}, "other"),
    ({"confirmed": "false"}, "order"),
    ({"subtype": "receive"}, "order"),
    ({"local_timestamp": "1700000000"}, "order"),
])
async def test_refusals_consume_nothing(env, over, presented):
    client, node, claims, served = env
    order, other = new_order_id(), new_order_id()
    node.send(HASH_A, order, **over)
    assert (await pay(client, "/paid/x", order if presented == "order" else other, HASH_A)).status == 402
    assert not claims.claimed(HASH_A) and not served
    node.send(HASH_A, order)
    assert (await pay(client, "/paid/x", order, HASH_A)).status == 200


async def test_malformed_headers_are_refused(env):
    client, node, claims, _ = env
    order = new_order_id()
    node.send(HASH_A, order)
    bad = [encode_payment(order, HASH_B), encode_payment("short", HASH_A), encode_payment(order, "xyz"), "%%%",
           base64.b64encode(b'{"scheme":"exact","network":"base","payload":{}}').decode()]
    for header in bad:
        assert (await client.get("/paid/x", headers={"X-PAYMENT": header})).status == 402, header
    assert not claims.claimed(HASH_A)


async def test_node_down_is_503_and_retry_succeeds(env):
    client, node, claims, _ = env
    order = new_order_id()
    node.send(HASH_A, order)
    node.up = False
    assert (await pay(client, "/paid/x", order, HASH_A)).status == 503
    assert not claims.claimed(HASH_A)
    node.up = True
    assert (await pay(client, "/paid/x", order, HASH_A)).status == 200


async def test_unreachable_node_is_503(aiohttp_client):
    order = new_order_id()
    app = web.Application(middlewares=[nano_pay_middleware(
        pay_to=PAY_TO, price="0.001", claims=MemoryClaimStore(),
        verifier=Verifier("http://127.0.0.1:9", timeout=2))])
    async def ok(request):
        return web.json_response({})

    app.router.add_get("/", ok)
    client = await aiohttp_client(app)
    assert (await pay(client, "/", order, HASH_A)).status == 503


def test_sqlite_claims_survive_reopen_and_refuse_reuse(tmp_path):
    path = str(tmp_path / "c.db")
    a, b = new_order_id(), new_order_id()
    assert SQLiteClaimStore(path).claim(HASH_A.lower(), a)
    again = SQLiteClaimStore(path)
    assert again.claimed(HASH_A)
    assert not again.claim(HASH_A, b)
    assert not again.claim(HASH_B, a)
    assert again.claim(HASH_B, b)


def test_configuration_is_checked():
    v = Verifier("https://node.example/rpc")
    with pytest.raises(ValueError):
        nano_pay_middleware(pay_to=GENESIS[:-1] + "4", price="1", verifier=v, claims=MemoryClaimStore())
    with pytest.raises(ValueError):
        nano_pay_middleware(pay_to=GENESIS, price="1e3", verifier=v, claims=MemoryClaimStore())
    for url in ["http://node.example/rpc", "https://u:p@node.example/rpc", "ftp://node.example", "nohost"]:
        with pytest.raises(ValueError):
            Verifier(url)
    for url in ["http://127.0.0.1:7076", "http://localhost:7076", "http://192.168.1.5:7076", "http://[::1]:7076"]:
        Verifier(url)
