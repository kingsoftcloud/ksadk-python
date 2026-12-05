import pytest
from pydantic import ValidationError

from ksadk.resource_runtime.contracts import (
    InvocationIdentity,
    ResourceBinding,
    ResourceConfig,
    ResourceRef,
    RetrievalPolicy,
    validate_resource_bindings,
)


def config(kind="knowledge-base", **policy):
    return ResourceConfig.model_validate(
        {
            "schemaVersion": 1,
            "binding": {
                "id": "binding-a",
                "connectionRef": "connection-a",
                "resource": {"kind": kind, "id": "resource-a", "region": "region-a"},
            },
            **policy,
        }
    )


def test_defaults_have_same_digest_as_explicit_policy():
    assert (
        config().digest == config(retrieval={"mode": "tool", "topK": 5, "maxChars": 16000}).digest
    )
    assert (
        config("skill-space").digest
        == config("skill-space", selectionMode="pinned", executionMode="outer-agent").digest
    )


@pytest.mark.parametrize(
    "policy",
    [
        {"schemaVersion": 2},
        {"schemaVersion": True},
        {"apiKey": "fake-secret"},
        {"retrieval": {"topK": True}},
        {"retrieval": {"maxChars": 0}},
        {"selectionMode": "discovery"},
    ],
)
def test_invalid_or_foreign_policy_rejected(policy):
    with pytest.raises(ValidationError):
        config(**policy)


def test_memory_cannot_carry_second_policy_source():
    with pytest.raises(ValidationError):
        config("memory-instance", recall={"enabled": True})


def test_skill_requires_exact_hash_and_discovery_cannot_pin():
    skill = {"skillId": "skill-a", "versionId": "version-a", "contentHash": "sha256:" + "a" * 64}
    assert (
        config("skill-space", selectedSkills=[skill]).selected_skills[0].version_id == "version-a"
    )
    for policy in (
        {"selectedSkills": [skill, skill]},
        {"selectedSkills": [skill], "selectionMode": "discovery"},
        {"selectedSkills": [{**skill, "contentHash": "latest"}]},
    ):
        with pytest.raises(ValidationError):
            config("skill-space", **policy)


def test_duplicate_binding_id_rejected():
    a = config()
    with pytest.raises(ValueError, match="IDs"):
        validate_resource_bindings((a, config("memory-instance")))


def test_duplicate_non_kb_kind_rejected():
    a = config("memory-instance")
    b = ResourceConfig.model_validate(
        {**a.model_dump(), "binding": {**a.binding.model_dump(), "id": "binding-b"}}
    )
    with pytest.raises(ValueError, match="non-knowledge-base"):
        validate_resource_bindings((a, b))


def test_multiple_kb_bindings_allowed():
    """Knowledge-base allows up to 10 bindings with distinct IDs."""
    a = config()  # knowledge-base, binding-a, resource-a
    b = ResourceConfig.model_validate(
        {
            **a.model_dump(),
            "binding": {
                **a.binding.model_dump(),
                "id": "binding-b",
                "resource": {"kind": "knowledge-base", "id": "resource-b", "region": "region-a"},
            },
        }
    )
    # Two KB bindings should be allowed (no exception)
    validate_resource_bindings((a, b))


def test_kb_bindings_exceed_10_rejected():
    """More than 10 knowledge-base bindings raises ValueError."""
    configs = []
    for i in range(11):
        configs.append(
            ResourceConfig.model_validate(
                {
                    "schemaVersion": 1,
                    "binding": {
                        "id": f"binding-{i}",
                        "connectionRef": "connection-a",
                        "resource": {
                            "kind": "knowledge-base",
                            "id": f"resource-{i}",
                            "region": "region-a",
                        },
                    },
                }
            )
        )
    with pytest.raises(ValueError, match="at most 10"):
        validate_resource_bindings(tuple(configs))


def test_retrieval_policy_custom_instruction():
    """RetrievalPolicy accepts custom_instruction field."""
    policy = RetrievalPolicy(custom_instruction="Use for product questions")
    assert policy.custom_instruction == "Use for product questions"
    # Default is empty string
    assert RetrievalPolicy().custom_instruction == ""


def test_partition_is_stable_across_sessions_and_isolates_users_accounts_and_agents():
    identity = InvocationIdentity(
        tenant_ref="tenant-a",
        resource_principal_ref="account-a",
        actor_ref="actor-a",
        memory_subject_ref="user-a",
        agent_id="agent-a",
        session_ref="session-a",
    )
    resource = ResourceRef(kind="memory-instance", id="memory-a", region="region-a")
    original = identity.memory_partition(resource)
    assert len(original) == 64
    assert original.startswith("mp1-")
    assert original[4:].isalnum()
    assert (
        identity.model_copy(update={"session_ref": "session-b"}).memory_partition(resource)
        == original
    )
    for field in ("tenant_ref", "resource_principal_ref", "memory_subject_ref", "agent_id"):
        assert (
            identity.model_copy(update={field: "different"}).memory_partition(resource) != original
        )
    assert identity.memory_partition(resource.model_copy(update={"id": "memory-b"})) != original
    assert identity.memory_partition(resource.model_copy(update={"region": "region-b"})) != original


# --- Multi-KB contract tests ---


def test_additional_dataset_ids_ok():
    """Single binding with additional_dataset_ids is valid."""
    config = ResourceConfig(
        binding=ResourceBinding(
            id="kb-1",
            connection_ref="conn",
            resource=ResourceRef(kind="knowledge-base", id="ds-a", region="cn-beijing-6"),
        ),
        additional_dataset_ids=("ds-b", "ds-c"),
    )
    assert len(config.additional_dataset_ids) == 2


def test_additional_dataset_ids_duplicate_primary_rejected():
    """additional_dataset_ids must not duplicate the primary dataset id."""
    import pytest
    with pytest.raises(ValueError, match="must not duplicate"):
        ResourceConfig(
            binding=ResourceBinding(
                id="kb-1",
                connection_ref="conn",
                resource=ResourceRef(kind="knowledge-base", id="ds-a", region="cn-beijing-6"),
            ),
            additional_dataset_ids=("ds-a",),
        )


def test_additional_dataset_ids_duplicate_within_rejected():
    """additional_dataset_ids must not contain duplicates."""
    import pytest
    with pytest.raises(ValueError, match="must not duplicate"):
        ResourceConfig(
            binding=ResourceBinding(
                id="kb-1",
                connection_ref="conn",
                resource=ResourceRef(kind="knowledge-base", id="ds-a", region="cn-beijing-6"),
            ),
            additional_dataset_ids=("ds-b", "ds-b"),
        )


def test_additional_dataset_ids_on_non_kb_rejected():
    """additional_dataset_ids is only valid for knowledge-base bindings."""
    import pytest
    with pytest.raises(ValueError, match="additional_dataset_ids is only valid"):
        ResourceConfig(
            binding=ResourceBinding(
                id="mem-1",
                connection_ref="conn",
                resource=ResourceRef(kind="memory-instance", id="mem-a", region="cn-beijing-6"),
            ),
            additional_dataset_ids=("ds-b",),
        )


def test_additional_retrievals_key_must_match_dataset_ids():
    """additional_retrievals keys must be a subset of additional_dataset_ids."""
    import pytest
    with pytest.raises(ValueError, match="additional_retrievals keys must match"):
        ResourceConfig(
            binding=ResourceBinding(
                id="kb-1",
                connection_ref="conn",
                resource=ResourceRef(kind="knowledge-base", id="ds-a", region="cn-beijing-6"),
            ),
            additional_dataset_ids=("ds-b",),
            additional_retrievals={"ds-c": RetrievalPolicy()},
        )


def test_canonical_bytes_digest_stability_no_multi_kb():
    """Single-KB config without multi-KB fields has same digest as before."""
    config = ResourceConfig(
        binding=ResourceBinding(
            id="kb-1",
            connection_ref="conn",
            resource=ResourceRef(kind="knowledge-base", id="ds-a", region="cn-beijing-6"),
        ),
    )
    digest = config.digest
    # Digest should be deterministic
    assert config.digest == digest
    # Adding additional_dataset_ids changes the digest
    config2 = ResourceConfig(
        binding=ResourceBinding(
            id="kb-1",
            connection_ref="conn",
            resource=ResourceRef(kind="knowledge-base", id="ds-a", region="cn-beijing-6"),
        ),
        additional_dataset_ids=("ds-b",),
    )
    assert config2.digest != digest


def test_canonical_bytes_omits_empty_multi_kb_fields():
    """canonical_bytes should not include empty additional_dataset_ids/retrievals."""
    config = ResourceConfig(
        binding=ResourceBinding(
            id="kb-1",
            connection_ref="conn",
            resource=ResourceRef(kind="knowledge-base", id="ds-a", region="cn-beijing-6"),
        ),
    )
    data = config.canonical_bytes()
    # Empty tuple/dict should not appear in canonical bytes
    assert b"additionalDatasetIds" not in data
    assert b"additionalRetrievals" not in data


def test_collect_dataset_instructions():
    """collect_dataset_instructions merges primary + additional instructions."""
    from ksadk.resource_runtime.contracts import collect_dataset_instructions

    config = ResourceConfig(
        binding=ResourceBinding(
            id="kb-1",
            connection_ref="conn",
            resource=ResourceRef(kind="knowledge-base", id="ds-a", region="cn-beijing-6"),
        ),
        retrieval=RetrievalPolicy(custom_instruction="primary instruction"),
        additional_dataset_ids=("ds-b",),
        additional_retrievals={"ds-b": RetrievalPolicy(custom_instruction="secondary instruction")},
    )
    instructions = collect_dataset_instructions(config)
    assert instructions == {"ds-a": "primary instruction", "ds-b": "secondary instruction"}


def test_collect_dataset_instructions_empty():
    """No instructions when no custom_instruction is set."""
    from ksadk.resource_runtime.contracts import collect_dataset_instructions

    config = ResourceConfig(
        binding=ResourceBinding(
            id="kb-1",
            connection_ref="conn",
            resource=ResourceRef(kind="knowledge-base", id="ds-a", region="cn-beijing-6"),
        ),
    )
    instructions = collect_dataset_instructions(config)
    assert instructions == {}


def test_identifier_rejects_slash():
    """Identifier pattern should reject slashes (consistent with images-side)."""
    import pytest
    with pytest.raises(ValueError):
        ResourceConfig(
            binding=ResourceBinding(
                id="kb-1",
                connection_ref="conn",
                resource=ResourceRef(kind="knowledge-base", id="ds/with/slash", region="cn-beijing-6"),
            ),
        )


def test_identifier_rejects_leading_underscore():
    """Identifier pattern should reject leading underscore (consistent with images-side)."""
    import pytest
    with pytest.raises(ValueError):
        ResourceConfig(
            binding=ResourceBinding(
                id="kb-1",
                connection_ref="conn",
                resource=ResourceRef(kind="knowledge-base", id="_leading", region="cn-beijing-6"),
            ),
        )


def test_multi_kb_worker_queries_every_bound_dataset_without_changing_limits():
    from ksadk.resource_runtime.worker import KnowledgeWorkerBinding

    cfg = config(
        retrieval={"topK": 2, "maxChars": 1000, "customInstruction": "primary hint"},
        additionalDatasetIds=["dataset-b"],
        additionalRetrievals={"dataset-b": {"customInstruction": "secondary hint"}},
    )
    bound = KnowledgeWorkerBinding(
        config=cfg, endpoint="https://knowledge.example.test", access_key="fake-access",
        secret_key="fake-secret",
    ).create_service()
    calls = []

    class Upstream:
        def call(self, action, arguments, **kwargs):
            assert action == "RetrieveKnowledge"
            calls.append(arguments["DatasetId"])
            return {"Records": [{"Score": 0.9, "Segment": {
                "Id": arguments["DatasetId"], "DocumentId": arguments["DatasetId"],
                "Content": "retrieved document", "Document": {"Name": "Fixture"},
            }}]}

    bound._client._aicp_client = Upstream()
    result = bound.search({"query": "question", "topK": 999})
    assert sorted(calls) == ["dataset-b", "resource-a"]
    assert result.status == "ok" and len(result.items) == 2
    assert bound._client.dataset_instructions == {
        "resource-a": "primary hint", "dataset-b": "secondary hint",
    }



def test_multi_kb_managed_projection_keeps_all_datasets_and_instructions():
    from ksadk.resource_runtime.managed_projection import project_managed_platform_resources

    cfg = config(
        retrieval={"customInstruction": "primary hint"},
        additionalDatasetIds=["dataset-b"],
        additionalRetrievals={"dataset-b": {"customInstruction": "secondary hint"}},
    )
    manifest = {"plugins": [{
        "plugin_ref": "plugin://kingsoftcloud.dsh-knowledge@0.1.0",
        "ecosystem": "dsh", "enabled": True, "components": ["dsh-knowledge"],
        "config": cfg.model_dump(by_alias=True, mode="json"),
    }]}
    projection = project_managed_platform_resources(manifest, process_env={})
    assert projection["env"]["KSADK_KB_DATASET_IDS"] == "resource-a,dataset-b"
    assert projection["env"]["KSADK_KB_INSTRUCTION_resource-a"] == "primary hint"
    assert projection["env"]["KSADK_KB_INSTRUCTION_dataset-b"] == "secondary hint"
