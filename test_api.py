import base64, json, os, tempfile, threading, unittest, urllib.request, urllib.error

_tmp = tempfile.mkdtemp()
os.environ.update(GWM_DB=os.path.join(_tmp, "t.db"), GWM_KYC_DIR=os.path.join(_tmp, "kyc"),
                  ADMIN_TOKEN="test-admin", DEV_MODE="1", TASK_REWARD="100")
import app  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402

SRV = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
BASE = f"http://127.0.0.1:{SRV.server_address[1]}"
threading.Thread(target=SRV.serve_forever, daemon=True).start()

PNG = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 50).decode()


def call(method, path, body=None, token=None, admin=False):
    h = {"Content-Type": "application/json"}
    if token: h["Authorization"] = "Bearer " + token
    if admin: h["X-Admin-Token"] = "test-admin"
    req = urllib.request.Request(BASE + path, json.dumps(body).encode() if body is not None else None, h, method=method)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def signup(phone, name="Test User", ref=None):
    _, o = call("POST", "/api/otp", {"phone": phone})
    code, r = call("POST", "/api/register", {"phone": phone, "otp": o["dev_code"], "name": name,
                                              "password": "password123", "ref": ref})
    assert code == 200, r
    return r["token"]


def verify(token):
    assert call("POST", "/api/kyc", {"mother_name": "Mama", "id_image": PNG, "signature": PNG}, token)[0] == 200
    uid = call("GET", "/api/me", token=token)[1]["id"]
    assert call("POST", "/api/admin/kyc/decide", {"user_id": uid, "approve": True}, admin=True)[0] == 200


def fund(token, amount_birr, method="CBE"):
    _, r = call("POST", "/api/deposit-request", {"method": method, "amount": amount_birr}, token)
    assert "t.me" in r["chat_url"] and method in r["message"]
    assert call("POST", "/api/admin/deposits/decide", {"id": r["request_id"], "approve": True}, admin=True)[0] == 200


class Flow(unittest.TestCase):
    def test_full_flow(self):
        a = signup("0911000001", "Abel")
        ref = call("GET", "/api/me", token=a)[1]["referral_code"]
        b = signup("0911000002", "Bela", ref)
        # one profile per phone
        self.assertEqual(call("POST", "/api/otp", {"phone": "+251911000002"})[0], 409)
        # no money actions without KYC
        self.assertEqual(call("POST", "/api/deposit-request", {"method": "CBE", "amount": 100}, b)[0], 403)
        verify(a); verify(b)
        fund(b, 1000)
        self.assertEqual(call("GET", "/api/me", token=b)[1]["balance"], 100000)
        self.assertEqual(call("POST", "/api/deposit-request", {"method": "FakeBank", "amount": 10}, b)[0], 400)
        # b sends to a: fee 1% = 5 Birr, a is b inviter -> L1 bonus 20% of fee = 1 Birr
        self.assertEqual(call("POST", "/api/transfer", {"phone": "0911000001", "amount": 500}, b)[0], 200)
        me_a = call("GET", "/api/me", token=a)[1]
        self.assertEqual(me_a["balance"], 50000 + 100)
        self.assertEqual(me_a["referral_earnings"], 100)
        # deposit task for b, then claim once only; reward paid from fee pool
        tasks = {t["key"]: t for t in call("GET", "/api/tasks", token=b)[1]["tasks"]}
        self.assertTrue(tasks["deposit"]["done"] and tasks["transfer"]["done"])
        before = call("GET", "/api/me", token=b)[1]["balance"]
        self.assertEqual(call("POST", "/api/tasks/claim", {"task": "deposit"}, b)[0], 200)
        self.assertEqual(call("POST", "/api/tasks/claim", {"task": "deposit"}, b)[0], 400)
        self.assertEqual(call("GET", "/api/me", token=b)[1]["balance"], before + 100)
        # invite task not done for b
        self.assertEqual(call("POST", "/api/tasks/claim", {"task": "invite"}, b)[0], 400)
        # a invited b today -> a can claim invite
        self.assertEqual(call("POST", "/api/tasks/claim", {"task": "invite"}, a)[0], 200)
        # books balance: all wallet money == approved deposits
        bal, dep = app.W.audit()
        self.assertEqual(bal, dep)

    def test_auth_and_admin_guards(self):
        self.assertEqual(call("GET", "/api/me")[0], 401)
        self.assertEqual(call("GET", "/api/admin/kyc")[0], 401)
        self.assertEqual(call("POST", "/api/login", {"phone": "0911999999", "password": "x"})[0], 401)
        self.assertEqual(call("POST", "/api/otp", {"phone": "123"})[0], 400)


if __name__ == "__main__":
    unittest.main()
