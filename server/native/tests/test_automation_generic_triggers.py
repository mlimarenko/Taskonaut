"""Tests for NormalizedEvent, universal TriggerFilters, @mention parsing, webhook auth, envelope mapping, and provider registry."""

import hashlib
import hmac
import json
import time
import unittest

from app.automation_providers import (
    PROVIDERS,
    ProviderAdapter,
    gitlab_dedup_key,
    mapped_webhook_dedup_key,
    planfix_dedup_key,
    providers_by_transport,
    register_provider,
)
from app.automation_sources import (
    CONTEXT_KEYS,
    EventActor,
    EventRef,
    EventTrigger,
    NormalizedEvent,
    TriggerFilters,
    WebhookAuthConfig,
    WebhookConnector,
    WebhookEnvelopeMapping,
    WebhookInput,
    WebhookMapping,
    contains_mention,
    evaluate_filters,
    example,
    extract_mentions,
    normalize,
)
from app.automation_webhook_auth import verify_webhook
from fastapi import HTTPException
from pydantic import ValidationError

from taskonaut.product_automation_definition import Definition
from taskonaut.product_automation_events import ProductAutomationEvents
from taskonaut.product_automations import definition_digest
from taskonaut.product_config import CORE_IDENTITY


class MentionParserTests(unittest.TestCase):
    def test_markdown_aware_mention_extraction(self):
        cases = {
            "Please @review-agent.": ("@review-agent",),
            "Please (@REVIEW-AGENT) and @qa_bot!": ("@review-agent", "@qa_bot"),
            "Please **@review-agent**:\n\n```\n@ignored\n```": ("@review-agent",),
            "Please @real-agent and \\@fake-agent": ("@real-agent",),
            "@review-agent-extra please": ("@review-agent-extra",),
            "@review-agent.foo please": ("@review-agent.foo",),
            "mail@review-agent": (),
            r"\@review-agent is not a request": (),
            "Yesterday I used `@review-agent`.": (),
            "Old comment:\n\n> please @review-agent": (),
            "```\n@review-agent\n```": (),
            "    @indented-code": (),
            "See [@review-agent](https://example.test/).": (),
            "Repeat @agent and @AGENT": ("@agent",),
        }
        for content, expected in cases.items():
            with self.subTest(content=content):
                self.assertEqual(extract_mentions(content), expected)
        self.assertFalse(contains_mention("@review-agent-extra please", "@review-agent"))
        self.assertFalse(contains_mention("@review-agent.foo please", "@review-agent"))
        self.assertTrue(contains_mention("Ping @Ops-Bot please", "@ops-bot"))
        self.assertFalse(contains_mention("Code `@ops-bot` only", "@ops-bot"))


class NormalizedEventAndFiltersTests(unittest.TestCase):
    def test_to_context_projects_existing_and_new_keys(self):
        event = NormalizedEvent(
            provider="custom",
            event_type="item.commented",
            action="create",
            resource_type="comment",
            resource_id="item-42:9",
            url="https://example.test/item/42#c9",
            actor=EventActor(username="alice", id="u1"),
            text_fields={"title": "Fix bug", "comment": "Hey @bot check this"},
            mentions=("@bot",),
            labels=("bug", "urgent"),
            state="open",
            conclusion="",
            ref=EventRef(branch="feat/x", target_branch="main", sha="abc123", paths=("server/app.py",)),
        )
        ctx = event.to_context(matched_mention="@bot")
        self.assertTrue(set(ctx.keys()) <= CONTEXT_KEYS)
        self.assertEqual(ctx["provider"], "custom")
        self.assertEqual(ctx["event"], "item.commented")
        self.assertEqual(ctx["item"], "item-42:9")
        self.assertEqual(ctx["title"], "Fix bug")
        self.assertEqual(ctx["body"], "Hey @bot check this")
        self.assertEqual(ctx["status"], "open")
        self.assertEqual(ctx["state"], "open")
        self.assertEqual(ctx["branch"], "feat/x")
        self.assertEqual(ctx["target_branch"], "main")
        self.assertEqual(ctx["paths"], ["server/app.py"])
        self.assertEqual(ctx["labels"], ["bug", "urgent"])
        self.assertEqual(ctx["mention"], "@bot")

    def test_universal_filters_predicates(self):
        base = NormalizedEvent(
            provider="custom",
            event_type="pr.updated",
            action="update",
            actor=EventActor(username="alice", id="u-1", is_bot=False),
            text_fields={"title": "Deploy fix", "description": "Hotfix for login", "comment": "Please @triage"},
            mentions=("@triage",),
            labels=("Bug", "backend"),
            state="Opened",
            ref=EventRef(branch="release/2.1", target_branch="main", paths=("server/app/auth.py", "docs/guide.md")),
        )
        self.assertTrue(evaluate_filters(base, TriggerFilters(event_types=("pr.updated",))))
        self.assertFalse(evaluate_filters(base, TriggerFilters(event_types=("issue.created",))))
        self.assertTrue(evaluate_filters(base, TriggerFilters(mention_handles=("@triage",), mention_fields=("comment",))))
        self.assertFalse(evaluate_filters(base, TriggerFilters(mention_handles=("@triage",), mention_fields=("title",))))
        self.assertTrue(evaluate_filters(base, TriggerFilters(labels_any=("bug", "frontend"))))
        self.assertFalse(evaluate_filters(base, TriggerFilters(labels_any=("frontend", "infra"))))
        self.assertTrue(evaluate_filters(base, TriggerFilters(labels_all=("bug", "BACKEND"))))
        self.assertFalse(evaluate_filters(base, TriggerFilters(labels_all=("bug", "frontend"))))
        self.assertTrue(evaluate_filters(base, TriggerFilters(states=("opened",))))
        self.assertFalse(evaluate_filters(base, TriggerFilters(states=("closed",))))
        self.assertFalse(evaluate_filters(base, TriggerFilters(exclude_authors=("@ALICE",))))
        self.assertFalse(evaluate_filters(base, TriggerFilters(exclude_authors=("u-1",))))
        self.assertTrue(evaluate_filters(base, TriggerFilters(exclude_authors=("dependabot",))))
        self.assertTrue(evaluate_filters(base, TriggerFilters(sender_type="human")))
        self.assertFalse(evaluate_filters(base, TriggerFilters(sender_type="bot")))
        bot_event = base.model_copy(update={"actor": EventActor(username="ci-bot", is_bot=True)})
        self.assertTrue(evaluate_filters(bot_event, TriggerFilters(sender_type="bot")))
        self.assertFalse(evaluate_filters(bot_event, TriggerFilters(sender_type="human")))
        self.assertTrue(evaluate_filters(base, TriggerFilters(branches=("release/*",))))
        self.assertFalse(evaluate_filters(base, TriggerFilters(branches=("main",))))
        self.assertTrue(evaluate_filters(base, TriggerFilters(path_globs=("server/**/*.py",))))
        self.assertTrue(evaluate_filters(base, TriggerFilters(path_globs=("docs/*.md",))))
        self.assertFalse(evaluate_filters(base, TriggerFilters(path_globs=("web/**/*.tsx",))))
        self.assertTrue(evaluate_filters(base, TriggerFilters(regex_match=r"Hotfix.*login")))
        self.assertFalse(evaluate_filters(base, TriggerFilters(regex_match=r"billing|invoice")))

    def test_self_mention_exclusion_and_override(self):
        self_event = NormalizedEvent(
            provider="custom",
            event_type="comment.created",
            actor=EventActor(username="Agent"),
            text_fields={"comment": "Calling @agent myself"},
        )
        self.assertFalse(evaluate_filters(self_event, TriggerFilters(mention_handles=("@agent",))))
        self.assertTrue(evaluate_filters(self_event, TriggerFilters(mention_handles=("@agent",), allow_self_mention=True)))

    def test_rejects_unsafe_regex_and_invalid_handles(self):
        with self.assertRaises(ValidationError):
            TriggerFilters(regex_match=r"(a+)+(?<=x)")
        with self.assertRaises(ValidationError):
            TriggerFilters(regex_match=r"(foo)\1")
        with self.assertRaises(ValidationError):
            TriggerFilters(mention_handles=("not-a-handle",))
        with self.assertRaises(ValidationError):
            WebhookAuthConfig(mode="hmac_sha256")

    def test_cross_provider_mentions_and_filters(self):
        # GitHub issue comment mention + labels + path_globs on push
        gh = EventTrigger(
            provider="github",
            event="issue_comment",
            repository="org/repo",
            repository_id=9,
            mention="@helper",
        )
        gh_payload = {
            "action": "created",
            "repository": {"id": 9, "full_name": "org/repo"},
            "sender": {"type": "User", "login": "alice", "id": 1},
            "issue": {"number": 5, "title": "Need help", "body": "desc", "labels": [{"name": "bug"}], "state": "open"},
            "comment": {"id": 11, "body": "Hey @helper look at this"},
        }
        ctx = normalize(gh, gh_payload, "issue_comment")
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx["mention"], "@helper")
        self.assertIsNone(normalize(gh, {**gh_payload, "comment": {"id": 11, "body": "`@helper`"}}, "issue_comment"))
        self.assertIsNone(normalize(gh, {**gh_payload, "sender": {"type": "User", "login": "helper", "id": 2}}, "issue_comment"))

        # GitHub push path_globs
        gh_push = EventTrigger(
            provider="github",
            event="push",
            repository="org/repo",
            repository_id=9,
            filters=TriggerFilters(branches=("main",), path_globs=("server/**/*.py",)),
        )
        push_payload = {
            "ref": "refs/heads/main",
            "after": "deadbeef",
            "repository": {"id": 9, "full_name": "org/repo"},
            "sender": {"type": "User", "login": "alice"},
            "head_commit": {"message": "Update"},
            "commits": [{"added": [], "modified": ["server/app/main.py"], "removed": []}],
        }
        self.assertIsNotNone(normalize(gh_push, push_payload, "push"))
        push_payload["commits"] = [{"added": [], "modified": ["README.md"], "removed": []}]
        self.assertIsNone(normalize(gh_push, push_payload, "push"))

        # Jira comment mention
        jira = EventTrigger(provider="jira", event="comment.created", mention="@triager")
        jira_payload = {
            "webhookEvent": "comment_created",
            "issue": {"key": "ENG-1", "self": "https://jira.example/1", "fields": {"summary": "Bug", "labels": ["ops"]}},
            "comment": {"body": "Ping @triager", "author": {"displayName": "bob", "accountId": "b1", "accountType": "atlassian"}},
        }
        self.assertEqual(normalize(jira, jira_payload)["mention"], "@triager")
        jira_payload["comment"]["author"]["displayName"] = "triager"
        self.assertIsNone(normalize(jira, jira_payload))

        # Session message mention
        sess = EventTrigger(provider="session", event="message.posted", mention="@assistant")
        sess_payload = {
            "event": "message.posted",
            "session_id": "a" * 32,
            "message_id": 1,
            "user_id": "alice",
            "body": "Please @assistant review",
            "conversation": [],
        }
        self.assertEqual(normalize(sess, sess_payload)["mention"], "@assistant")

        # Slack message mention
        slack = EventTrigger(provider="slack", event="message.posted", channel_id="C12345678", mention="@oncall")
        slack_payload = {
            "event": {"type": "message", "channel": "C12345678", "text": "Help @oncall", "ts": "1234567890.123456", "user": "U1"},
        }
        self.assertEqual(normalize(slack, slack_payload)["mention"], "@oncall")


class WebhookAuthAndEnvelopeTests(unittest.TestCase):
    def test_custom_hmac_sha256_and_event_header(self):
        secret = b"super-secret-signing-key"
        body = b'{"event":"ticket.created","id":"t1"}'
        sig = hmac.new(secret, body, hashlib.sha256).hexdigest()
        auth = WebhookAuthConfig(
            mode="hmac_sha256",
            signature_header="X-Custom-Sig",
            signature_prefix="v1=",
            event_header="X-Custom-Event",
        )
        delivery, payload, event_header = verify_webhook(
            "webhook", secret, body,
            {"x-custom-sig": f"v1={sig}", "x-custom-event": "ticket.created", "x-taskonaut-event-id": "evt-1"},
            auth=auth,
        )
        repeated, _, _ = verify_webhook(
            "webhook", secret, body, {"x-custom-sig": f"v1={sig}", "x-taskonaut-event-id": "evt-2"}, auth=auth,
        )
        self.assertEqual(delivery, repeated)
        self.assertEqual(payload["id"], "t1")
        self.assertEqual(event_header, "ticket.created")
        with self.assertRaises(HTTPException) as bad:
            verify_webhook("webhook", secret, body, {"x-custom-sig": sig}, auth=auth)
        self.assertEqual(bad.exception.status_code, 401)

    def test_bearer_and_taskonaut_hmac_modes(self):
        secret = b"bearer-secret-value-123"
        body = b'{"event":"ping"}'
        bearer = WebhookAuthConfig(mode="bearer")
        delivery, payload, _ = verify_webhook(
            "webhook", secret, body, {"Authorization": f"Bearer {secret.decode()}"}, auth=bearer,
        )
        self.assertTrue(delivery.startswith("webhook:"))
        self.assertEqual(payload, {"event": "ping"})
        with self.assertRaises(HTTPException):
            verify_webhook("webhook", secret, body, {"Authorization": "Bearer wrong"}, auth=bearer)
        with self.assertRaises(HTTPException):
            verify_webhook("planfix", secret, body, {"Authorization": f"Bearer {secret.decode()}"}, auth=bearer)

        ts = str(int(time.time()))
        eid = "evt-42"
        sig = "sha256=" + hmac.new(secret, f"{ts}.{eid}.".encode() + body, hashlib.sha256).hexdigest()
        thmac = WebhookAuthConfig(mode="taskonaut_hmac")
        delivery, _, _ = verify_webhook(
            "webhook", secret, body,
            {"x-taskonaut-timestamp": ts, "x-taskonaut-event-id": eid, "x-taskonaut-signature": sig},
            auth=thmac,
        )
        self.assertEqual(delivery, "webhook:evt-42")
        with self.assertRaises(HTTPException):
            verify_webhook(
                "webhook", secret, body,
                {"x-taskonaut-timestamp": "1000", "x-taskonaut-event-id": eid, "x-taskonaut-signature": sig},
                auth=thmac,
            )

    def test_envelope_mapping_and_composition_with_webhook_mapping(self):
        envelope = WebhookEnvelopeMapping(
            event_type="meta.type",
            action="meta.action",
            resource_type=("resource", "kind"),
            resource_id="resource.id",
            url="resource.url",
            actor_username="author.handle",
            actor_is_bot="author.bot",
            title="content.title",
            comment="content.comment",
            labels="content.tags",
            state="content.state",
            branch="git.branch",
            paths="git.files",
        )
        trigger = EventTrigger(
            provider="webhook",
            event="ticket.commented",
            webhook_envelope=envelope,
            webhook_mapping=WebhookMapping(
                event_path=("meta", "type"),
                resource_path=("resource", "id"),
                version_path=("meta", "version"),
                inputs=(WebhookInput(name="ticket_id", path=("resource", "id"), type="string"),),
            ),
            filters=TriggerFilters(mention_handles=("@support",), labels_any=("vip",), path_globs=("billing/**",)),
        )
        payload = {
            "meta": {"type": "ticket.commented", "action": "create", "version": "v1"},
            "resource": {"kind": "ticket", "id": "T-99", "url": "https://desk.example/T-99"},
            "author": {"handle": "customer", "bot": False},
            "content": {
                "title": "Invoice issue",
                "comment": "Please @support help",
                "tags": [{"name": "vip"}, {"name": "billing"}],
                "state": "open",
            },
            "git": {"branch": "refs/heads/main", "files": ["billing/invoice.py"]},
        }
        ctx = normalize(trigger, payload)
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx["inputs"], {"ticket_id": "T-99"})
        self.assertEqual(ctx["mention"], "@support")
        self.assertEqual(ctx["labels"], ["vip", "billing"])
        self.assertEqual(ctx["branch"], "main")
        self.assertEqual(ctx["paths"], ["billing/invoice.py"])
        payload["content"]["comment"] = "No mention here"
        self.assertIsNone(normalize(trigger, payload))


class WebhookConnectorTests(unittest.TestCase):
    def setUp(self):
        self.catalogue = {
            "name": "Operations",
            "events": [
                {"id": "alert.open", "label": "Critical incident", "where": [
                    {"path": ["incident", "severity"], "one_of": ["critical", "emergency"]},
                    {"path": ["active"], "one_of": [True]},
                ]},
                {"id": "alert.closed", "label": "Recovery", "where": [{"path": ["active"], "one_of": [False]}]},
            ],
            "envelope": {"title": ["incident", "name"], "state": ["incident", "severity"]},
        }
        self.source = {"provider": "webhook", "event": "alert.open", "webhook_connector": self.catalogue}

    def test_selected_event_requires_all_typed_conditions_and_projects_only_declared_data(self):
        trigger = EventTrigger.model_validate(self.source)
        sample = example(trigger)
        self.assertEqual(sample, {"incident": {"severity": "critical"}, "active": True})
        payload = {**sample, "event": "forged", "private": "unmapped"}
        payload["incident"]["name"] = "DatabaseDown"
        context = normalize(trigger, payload)
        self.assertEqual((context["event"], context["title"], context["body"]), ("alert.open", "DatabaseDown", ""))
        self.assertNotIn("unmapped", json.dumps(context))
        self.assertEqual(PROVIDERS["webhook"].extract(trigger, payload, "").to_context(), context)
        for value in (1, "true", None, [], {}, False):
            self.assertIsNone(normalize(trigger, payload | {"active": value}))
        numeric = trigger.model_dump(mode="json")
        numeric["webhook_connector"]["events"][0]["where"][1]["one_of"] = [1]
        self.assertNotEqual(trigger, EventTrigger.model_validate(numeric))
        self.assertIsNone(normalize(trigger, {"active": True}))
        filtered = EventTrigger.model_validate(self.source | {"filters": {"states": ["emergency"]}})
        self.assertIsNone(normalize(filtered, payload))
        payload["incident"]["severity"] = "emergency"
        self.assertIsNotNone(normalize(filtered, payload))
        closed = EventTrigger.model_validate(self.source | {"event": "alert.closed"})
        self.assertIsNone(normalize(closed, payload))
        self.assertEqual(normalize(closed, {"active": False})["event"], "alert.closed")

    def test_rejects_ambiguous_or_unbounded_descriptions(self):
        first = self.catalogue["events"][0]
        for patch in (
            {"events": [first, first]}, {"events": []}, {"secret": "not-an-auth-config"},
            {"envelope": {"event_type": ["kind"]}}, {"events": [first | {"where": []}]},
            {"events": [first | {"where": [*first["where"], {"path": ["incident"], "one_of": ["x"]}]}]},
            {"events": [first | {"where": [{"path": ["active"], "one_of": [None]}]}]},
            {"events": [first | {"where": [{"path": ["active"], "one_of": [2**53]}]}]},
        ):
            with self.subTest(patch=patch), self.assertRaises(ValidationError):
                WebhookConnector.model_validate(self.catalogue | patch)
        for patch in ({"event": "*"}, {"provider": "github"}, {"payload_pattern": ".*"}, {"webhook_envelope": {}}):
            with self.subTest(patch=patch), self.assertRaises(ValidationError):
                EventTrigger.model_validate(self.source | patch)

    def test_one_authenticated_receiver_can_select_multiple_events_alongside_a_schedule(self):
        definition = Definition.model_validate({
            "name": "On call", "prompt": "Report the incident.",
            "triggers": [{"id": "on", "event": self.source},
                         {"id": "off", "event": self.source | {"event": "alert.closed"}},
                         {"id": "daily", "schedule": {"frequency": "daily"}}],
        })
        self.assertEqual(Definition.model_validate_json(definition.model_dump_json()), definition)
        recovery = ProductAutomationEvents.match(definition, "webhook", {"active": False})
        self.assertEqual(recovery["matched_trigger_ids"], ["off"])
        ambiguous = definition.model_dump(mode="json")
        ambiguous["triggers"][1]["event"]["event"] = "alert.open"
        with self.assertRaises(HTTPException) as refused:
            ProductAutomationEvents.match(
                Definition.model_validate(ambiguous), "webhook", example(definition.triggers[0].event),
            )
        self.assertEqual(refused.exception.status_code, 422)
        for change in ({"webhook_connector": None}, {"webhook_auth": {"mode": "bearer"}}):
            data = definition.model_dump(mode="json")
            data["triggers"][1]["event"].update(change)
            with self.assertRaises(ValidationError):
                Definition.model_validate(data)


class ProviderRegistryTests(unittest.TestCase):
    def test_builtin_registry_and_custom_registration(self):
        self.assertEqual(providers_by_transport("connected_webhook"), frozenset({"gitlab", "planfix"}))
        self.assertEqual(providers_by_transport("instance_push"), frozenset({"slack"}))
        self.assertIn("youtrack", providers_by_transport("poll"))
        self.assertIn("webhook", providers_by_transport("webhook"))
        self.assertEqual(
            gitlab_dedup_key("fallback", {"repository_id": 1, "note_id": 2}, endpoint="https://gl.test"),
            gitlab_dedup_key("other", {"repository_id": 1, "note_id": 2}, endpoint="https://gl.test"),
        )
        self.assertEqual(
            planfix_dedup_key(
                "fallback",
                {"inputs": {"project_id": 7, "task_id": 9, "transition_id": "t1"}},
                instance_id="inst-1",
            ),
            "planfix:inst-1:7:9:t1",
        )
        self.assertTrue(
            mapped_webhook_dedup_key("f", {"inputs": {}, "resource": "r1", "version": "v1"}).startswith("mapped-webhook:"),
        )

        custom = ProviderAdapter(
            name="test_custom_provider",
            transport="webhook",
            extract=lambda trigger, payload, header: NormalizedEvent(
                provider="test_custom_provider", event_type=trigger.event, resource_id="x1",
            ),
        )
        register_provider(custom)
        try:
            self.assertIs(PROVIDERS["test_custom_provider"], custom)
            self.assertIn("test_custom_provider", providers_by_transport("webhook"))
        finally:
            PROVIDERS.pop("test_custom_provider", None)

    def test_definition_digest_excludes_new_optional_fields_when_none(self):
        legacy = Definition.model_validate({
            "name": "Digest check",
            "prompt": "Keep digest stable.",
            "triggers": [{"id": "t1", "event": {
                "provider": "gitlab", "event": "merge_request", "repository": "org/app", "repository_id": 17,
            }}],
            "graph": {"id": "review", "revision": 2},
            "harness": CORE_IDENTITY,
        })
        dumped = legacy.model_dump(mode="json")
        ev = dumped["triggers"][0]["event"]
        for field in ("filters", "webhook_auth", "webhook_envelope", "webhook_connector"):
            self.assertNotIn(field, ev)
        self.assertNotIn("target_branches", TriggerFilters(labels_any=("bug",)).model_dump())
        with_filters = legacy.model_copy(update={
            "triggers": [legacy.triggers[0].model_copy(update={
                "event": legacy.triggers[0].event.model_copy(update={
                    "filters": TriggerFilters(labels_any=("bug",)),
                }),
            })],
        })
        self.assertNotEqual(definition_digest(legacy), definition_digest(with_filters))


if __name__ == "__main__":
    unittest.main()
