import assert from "node:assert/strict";
import test from "node:test";

import { accountState, pickAccount } from "./accountData.js";

const good = { net_liquidation: 5000, total_cash: 4000, buying_power: 8000 };

test("an OK reply with an empty account is a failed read, with the server's reason", () => {
  assert.deepEqual(accountState({ account: {}, note: "Alpaca not connected." }), { account: null, error: "Alpaca not connected" });
  for (const odd of [{ account: {} }, { account: null }, {}, null, { account: { net_liquidation: null } }]) {
    const s = accountState(odd);
    assert.equal(s.account, null);
    assert.equal(s.error, "the broker can't be read right now");
  }
});

test("real balances, a zero one included, are no error", () => {
  assert.deepEqual(accountState({ account: good, note: null }), { account: good, error: null });
  assert.equal(accountState({ account: { net_liquidation: 0 } }).error, null);
});

test("an empty live feed never hides the polled balances or the warning", () => {
  assert.equal(pickAccount({}, good), good);
  assert.equal(pickAccount(good, null), good);
  assert.equal(pickAccount({}, null), null);
  assert.equal(pickAccount(undefined, undefined), null);
});
