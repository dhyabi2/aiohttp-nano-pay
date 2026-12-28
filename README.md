# aiohttp-nano-pay

[aiohttp.web](https://docs.aiohttp.org) middleware that charges each request in **Nano (XNO)**. Payments go straight to your own account, and **your own node** checks them. There is no processor and no key on the server, and each payment is accepted once.

A request without payment gets a **402** with x402-style requirements: `network: "nano:mainnet"`, `scheme: "exact"`, `payTo`, and `maxAmountRequired` in raw (1 XNO = 10^30 raw).

```python
from aiohttp import web
from aiohttp_nano_pay import SQLiteClaimStore, Verifier, nano_pay_middleware, payment

async def report(request):
    paid = payment(request)            # block_hash, payer, amount_raw, order_id
    return web.json_response({"paid_by": paid.payer})

app = web.Application(middlewares=[nano_pay_middleware(
    pay_to="nano_1yourshop...",
    price="0.001",                                  # XNO per request, or a function of the request
    paths=["/api"],                                 # charged path prefixes (default: everything)
    verifier=Verifier("http://127.0.0.1:7076"),     # https, or http to loopback/private
    claims=SQLiteClaimStore("nano-claims.db"),
)])
app.router.add_get("/api/report", report)
web.run_app(app)
```

```
pip install git+https://github.com/dhyabi2/aiohttp-nano-pay
```

## Paying

1. Make a random order id: `new_order_id()`.
2. Send **exactly** `maxAmountRequired` raw to `payTo`. On that send block, set the representative to `commitment_account(order_id, payTo, maxAmountRequired)`.
3. Once the block is confirmed, repeat the request with `X-PAYMENT: encode_payment(order_id, block_hash)`.

Only the hash of the order id is on the ledger, so someone who sees the block cannot present it first. The binding (`xno-binding/v1/rep`) and its test vectors are shared with [starlette-nano-pay](https://github.com/dhyabi2/starlette-nano-pay), [echo-nano-pay](https://github.com/dhyabi2/echo-nano-pay), [fiber-nano-pay](https://github.com/dhyabi2/fiber-nano-pay) and [hono-nano-pay](https://github.com/dhyabi2/hono-nano-pay).

The middleware calls only `block_info`, with aiohttp's own client, and checks that the block is:

- a confirmed `send` state block;
- to `pay_to`;
- for exactly the price;
- carrying the commitment for that order id;
- seen within `Verifier(max_age=900)` seconds.

The block and order id are then claimed before your handler runs. The response carries `X-PAYMENT-RESPONSE: <block hash>`.

| Outcome | Status |
|---|---|
| No payment, or a refused payment | 402 with the requirements and the reason |
| Payment already used | 402 |
| Node unreachable | 503. Nothing is consumed, so retry with the same payment |

`Verifier(url, headers={...}, session=...)` adds headers, such as an API key, and can reuse a `ClientSession`.

## Claim stores

- `SQLiteClaimStore(path)`: UNIQUE constraints make a claim atomic across the worker processes of one host, and claims survive restarts. Calls run in a thread, so they never block the loop.
- `MemoryClaimStore()`: for tests.
- For several hosts, implement `claim(block_hash, order_id) -> bool` and `claimed(block_hash) -> bool` on a shared atomic store.

## Limits

- The payment is consumed before your handler runs. If your handler fails, or no route matches, the payer has paid.
- Paying changes the sender's representative until its next block, so pay from a dedicated spending account.
- Refunds are manual.

## Tests

Tested with aiohttp 3.14 on Python 3.14.

```
pip install -e ".[test]"
pytest
NANO_LIVE_RPC=https://your-node pytest tests/test_live.py
```

The tests run a real aiohttp app against a fake node server. They cover:

- address and commitment vectors;
- the 402 body;
- single use on any path, with both claim stores;
- every refusal, with nothing consumed;
- node failure and an unreachable node;
- SQLite persistence;
- configuration checks.

The live test checks a real mainnet send block.

## License

MIT
