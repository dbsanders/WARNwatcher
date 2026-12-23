"""Exercise the read-only account API against in-memory DynamoDB and fake email."""
import hashlib
import io
import json
import os
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from botocore.exceptions import ClientError

from local_aws import sandbox


ADMIN = "admin@example.invalid"
DIGEST = hashlib.sha256(ADMIN.encode()).hexdigest()
OTHER = "reader@example.invalid"


class AccountTests(unittest.TestCase):
    def setUp(self):
        self.api, _, self.inbox = self.enterContext(sandbox(monitoring=True))
        os.environ["ADMIN_EMAIL_SHA256"] = DIGEST
        self.uid = self.signup(ADMIN, email_verified=True)
        self.token = self.api.issue_token(self.uid, ADMIN)

    def signup(self, email, **fields):
        uid = f"email#{email}"
        self.api.users_table.put_item(Item={"user_id": uid, "email": email, **fields})
        return uid

    def request(self, path="/admin/users", *, token=None, status=200, body=None, method=None):
        auth = self.token if token is None else token
        result = self.api.handler({
            "requestContext": {"http": {"method": method or ("GET" if path == "/me" else "POST")}},
            "rawPath": path,
            "body": json.dumps(body if body is not None else {}),
            "headers": {"Authorization": f"Bearer {auth}"} if auth else {},
        }, None)
        self.assertEqual(status, result["statusCode"])
        self.assertEqual("private, no-store", result["headers"]["Cache-Control"])
        payload = json.loads(result["body"])
        if status != 200:
            self.assertEqual({"message"}, payload.keys())
        return payload

    def test_authentication_fails_closed_before_directory_access(self):
        with patch.object(self.api, "AUTH_TOKEN_TTL_SEC", 0):
            expired = self.api.issue_token(self.uid, ADMIN)
        tokens = [
            "", "bad", self.token + "!", expired,
            self.api.issue_password_reset_token(self.uid, ADMIN),
            self.api.issue_email_verification_token(self.uid, ADMIN),
            self.api.issue_token(self.uid, ""),
            self.api.issue_token(self.uid, OTHER),
            self.api.issue_token(f"email#{OTHER}", ADMIN),
            self.api.issue_token(f"email#{OTHER}", OTHER),
        ]
        with patch.object(self.api.users_table, "scan") as scan:
            for token in tokens:
                for path in ("/me", "/admin/users"):
                    self.request(path, token=token, status=401)
            self.api.users_table.put_item(Item={"user_id": self.uid, "email": OTHER, "email_verified": True})
            self.request(status=401)
            scan.assert_not_called()

    def test_role_comes_from_current_verified_account_and_config_only(self):
        self.assertEqual({"role": "admin"}, self.request("/me"))
        with patch.object(self.api.users_table, "scan") as scan:
            for value in ("", "a" * 64, DIGEST[:-1], DIGEST + " ", ADMIN):
                with patch.dict(os.environ, ADMIN_EMAIL_SHA256=value):
                    self.assertEqual({"role": "user"}, self.request("/me"))
                    self.request(status=403)
            for flag in ({}, {"email_verified": False}, {"email_verified": "true"}, {"email_verified": 1}):
                self.signup(ADMIN, **flag, role="admin", is_admin=True, pilot_enabled=True)
                self.assertEqual({"role": "user"}, self.request("/me"))
                self.request(status=403)
            uid = self.signup(OTHER, email_verified=True, role="admin", pilot_enabled=True)
            token = self.api.issue_token(uid, OTHER)
            self.assertEqual({"role": "user"}, self.request("/me", token=token))
            self.request(token=token, status=403, body={"role": "admin", "email": ADMIN})
            self.api.users_table.delete_item(Key={"user_id": self.uid})
            self.request(status=401)
            scan.assert_not_called()

    def test_two_verified_admins_and_removal_take_effect_with_existing_sessions(self):
        second = self.signup(OTHER, email_verified=True)
        reader = "regular@example.invalid"
        regular = self.signup(reader, email_verified=True, role="admin")
        new_token = self.api.issue_token(second, OTHER)
        regular_token = self.api.issue_token(regular, reader)
        second_digest = hashlib.sha256(OTHER.encode()).hexdigest()
        self.request(token=new_token, status=403)
        with patch.dict(os.environ, ADMIN_EMAIL_SHA256=",".join([DIGEST, second_digest])):
            for token in (self.token, new_token):
                self.assertEqual({"role": "admin"}, self.request("/me", token=token))
                rows = self.request(token=token)["users"]
                self.assertEqual({ADMIN, OTHER}, {u["email"] for u in rows if u["role"] == "admin"})
            self.request(token=regular_token, status=403)
            self.signup(OTHER, email_verified=False)
            self.request(token=new_token, status=403)
            self.assertEqual({"role": "admin"}, self.request("/me"))
            self.signup(OTHER, email_verified=True)
        self.assertEqual({"role": "user"}, self.request("/me", token=new_token))
        self.request(token=new_token, status=403)
        self.assertEqual({"role": "admin"}, self.request("/me"))

    def test_malformed_digest_list_cannot_grant_access(self):
        for value in (DIGEST + ",", "," + DIGEST, DIGEST + "," + OTHER, DIGEST + ",*"):
            with self.subTest(config=value[-1:]), patch.dict(os.environ, ADMIN_EMAIL_SHA256=value):
                self.assertEqual({"role": "user"}, self.request("/me"))
                self.request(status=403)

    def test_only_requested_fields_and_distinct_company_counts(self):
        when = "2026-04-05T09:14:00+00:00"
        uid = self.signup(OTHER, created_at=when, email_verified_at=when, email_verified=True,
                          password_hash="private", verification_token_hash="private", role="admin")
        self.signup("pending@example.invalid", email_verified=False)
        self.signup("legacy@example.invalid")
        self.signup("unknown@example.invalid", email_verified="true", created_at=123)
        for i, watch in enumerate([
            {"company": "Acme LLC", "is_enabled": False}, {"company": "ACME, Inc."},
            {"company": "Paused", "is_enabled": False}, {"company": "paused", "is_enabled": False},
            {"patterns": [r"Legacy\ Company"]}, {"company": "legacy company"},
            {"company": "..."},
        ]):
            self.api.watchlists_table.put_item(Item={"user_id": uid, "watch_id": str(i), **watch})

        users, watches = self.api.users_table, self.api.watchlists_table
        before = (users.scan()["Items"], watches.scan()["Items"])
        query = watches.query
        with (patch.object(users, "get_item", wraps=users.get_item) as get,
              patch.object(users, "scan", wraps=users.scan) as scan,
              patch.object(watches, "query", side_effect=lambda **kw: query(Limit=2, **kw)) as reads):
            page = self.request()
        self.assertTrue(get.call_args.kwargs["ConsistentRead"])
        self.assertTrue(scan.call_args.kwargs["ConsistentRead"])
        self.assertEqual(25, scan.call_args.kwargs["Limit"])
        self.assertEqual("SPECIFIC_ATTRIBUTES", scan.call_args.kwargs["Select"])
        for call in (get.call_args, scan.call_args):
            fields = set(call.kwargs["ProjectionExpression"].split(", "))
            self.assertLessEqual(fields, {"user_id", "email", "email_verified", "created_at", "email_verified_at"})
        self.assertTrue(any("ExclusiveStartKey" in call.kwargs for call in reads.call_args_list))
        self.assertTrue(all(call.kwargs["ConsistentRead"] for call in reads.call_args_list))
        self.assertEqual({"users", "next_cursor"}, page.keys())
        self.assertIsNone(page["next_cursor"])
        rows = {user["email"]: user for user in page["users"]}
        self.assertEqual({
            "email": OTHER, "email_verified": True, "role": "user",
            "created_at": when, "email_verified_at": when,
            "company_count": 3, "active_company_count": 2,
        }, rows[OTHER])
        self.assertEqual("admin", rows[ADMIN]["role"])
        self.assertEqual(0, rows[ADMIN]["company_count"])
        self.assertIs(rows["pending@example.invalid"]["email_verified"], False)
        for key in ("legacy@example.invalid", "unknown@example.invalid"):
            self.assertIsNone(rows[key]["email_verified"])
            self.assertIsNone(rows[key]["created_at"])
            self.assertIsNone(rows[key]["email_verified_at"])
        self.assertEqual(before, (users.scan()["Items"], watches.scan()["Items"]))
        self.assertEqual([], self.inbox.messages)

    def test_pages_use_signed_cursors_and_recheck_access(self):
        emails = {f"subscriber{i}@example.invalid" for i in range(29)}
        for email in emails:
            self.signup(email)
        first = self.request()
        self.assertEqual(25, len(first["users"]))
        cursor = first["next_cursor"]
        self.assertIsInstance(cursor, str)
        self.request(token=cursor, status=401)
        last = self.request(body={"cursor": cursor})
        self.assertIsNone(last["next_cursor"])
        self.assertEqual(5, len(last["users"]))
        self.assertEqual(emails | {ADMIN}, {u["email"] for u in first["users"] + last["users"]})
        self.signup(ADMIN, email_verified=False)
        self.request(body={"cursor": cursor}, status=403)

    def test_invalid_requests_do_not_scan(self):
        cursor = self.api.admin_cursor(self.uid)
        altered = cursor[:-1] + ("A" if cursor[-1] != "A" else "B")
        with patch.object(self.api.users_table, "scan") as scan:
            for value in (None, False, {}, [], "", self.token, altered, "!" + cursor, "A" * 4096, "é"):
                self.request(body={"cursor": value}, status=400)
            self.request(body={"limit": 99}, status=400)
            self.request(body=[], status=400)
            self.request(method="GET", status=405)
            self.request("/me", method="POST", status=405)
            scan.assert_not_called()

    def test_read_failures_hide_errors_and_pii(self):
        error = ClientError({"Error": {"Code": "AccessDenied", "Message": ADMIN}}, "GetItem")
        for table, method in ((self.api.users_table, "get_item"), (self.api.users_table, "scan"),
                              (self.api.watchlists_table, "query")):
            with patch.object(table, method, side_effect=error), redirect_stdout(io.StringIO()) as logs:
                body = self.request(status=503)
            self.assertNotIn(ADMIN, str(body) + logs.getvalue())
        with patch.object(self.api.users_table, "get_item", side_effect=ValueError(ADMIN)), \
                redirect_stdout(io.StringIO()) as logs:
            body = self.request("/me", status=500)
        self.assertNotIn(ADMIN, str(body) + logs.getvalue())


if __name__ == "__main__":
    unittest.main()
