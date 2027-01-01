# Versioned product knowledge

The [Orders map](../examples/orders/src/qa_product_orders/knowledge.json)
publishes stable feature IDs for clients that share the product catalog.
Build the runtime and Orders plugin from the same checkout. From the
[installed example](../examples/orders/README.md#independent-plugin-package),
inspect the validated data without a profile, model or server.

```python
from qa_product_orders import product_knowledge

knowledge = product_knowledge()
cancel = next(item for item in knowledge.features if item.id == "order.cancel")
assert cancel.operations == ("orders.cancel",)
assert "req-2" in cancel.requirements
```

The same JSON is available in the `orders-knowledge` guide returned by
`product_plugin()`. The existing `orders-lifecycle` guide stays available.
The guide describes capabilities. A caller must still obtain authorization
and choose how to check results.

## Publishing a map

1. Use the [qa.knowledge/v1 schema](schemas/knowledge-v1.json). The map
   version scopes entity, state and feature IDs. Keep IDs stable across
   revisions and bump the version when changing meanings or bindings.
2. Link each feature to an entity, its relevant states, a requirements
   source and section IDs, a contract source and catalog operation IDs.
   Orders maps `req-2` to numbered item 2 in the pinned
   [requirements](../examples/orders/src/qa_product_orders/requirements.md).
   Operation configuration, inputs and effects remain in the catalog.
3. The trusted plugin selects files and constructs `qa_runtime.knowledge.Artifact`
   indexes from their bytes. Supply the source kind, version and available
   section or contract operation IDs. Map data cannot select paths, invoke
   tools or contain executable templates.
4. Call `qa_runtime.knowledge.load_knowledge` with the map path, expected
   product, loaded operation registry and artifact indexes. Publish the
   returned immutable document only after validation. See the
   [Orders loader](../examples/orders/src/qa_product_orders/__init__.py).

The loader checks IDs and links, verifies exact source bytes with SHA-256
and compares each operation's `contractRef` artifact, version, checksum and
operation ID with the indexed contract. Missing references, ambiguous keys,
unknown fields and stale pins fail loading with `KNOWLEDGE_INVALID`.
The JSON Schema checks structure. Loading also checks the external catalog
and sources. Review changed requirements and contract semantics separately.
QA-specific prerequisites, evidence policy and verdicts stay in the caller.
