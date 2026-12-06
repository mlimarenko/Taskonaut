# Changelog

## 0.0.3

- Route manually submitted bugs and feature requests without a model call.
  Independent evidence gates can ask for clarification or stop the task before
  implementation.
- An approved plan can start a private delivery session scoped to one GitLab
  project in a split installation. Acceptance requires CI, technical and product
  judgments, and a human decision for the same merge request head. Taskonaut
  does not merge this request. See the [reviewed delivery guide](server/docs/reviewed-delivery.md).
- Revisit only the steps affected by a rejected review. A developer can return
  a rejected merge request to a configured private review process without
  changing the existing request.
- Generic webhooks can start a published graph with named, typed inputs and
  suppress repeated delivery of the same object version.
- The workspace footer shows the running version, the public GitHub source, a
  newer public release when one exists, and the OpenAPI document.

## 0.0.2

- Route manually submitted bugs and feature requests without a model call.
  Independent evidence gates can ask for clarification or stop the task before
  implementation.
- An approved plan can start a private delivery session scoped to one GitLab
  project in a split installation. Acceptance requires CI, technical and product
  judgments, and a human decision for the same merge request head. Taskonaut
  does not merge this request. See the [reviewed delivery guide](server/docs/reviewed-delivery.md).
- Revisit only the steps affected by a rejected review. A developer can return
  a rejected merge request to a configured private review process without
  changing the existing request.
- Generic webhooks can start a published graph with named, typed inputs and
  suppress repeated delivery of the same object version.

## 0.0.1

- Initial public source release of Taskonaut, a self-hosted AI workspace with
  durable sessions, connected services, and optional prepared runner slots.
- The server and runner build from source without a private package registry.
  The Docker guide explains how to configure storage, Temporal, and inference.
