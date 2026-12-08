"""Versioned resource declarations. Credentials are resolved outside these models."""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator

from ksadk.plugins.contracts import PluginContractModel

Identifier = Annotated[str, Field(strict=True, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")]
Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
ResourceKind = Literal["knowledge-base", "memory-instance", "skill-space"]


class ResourceRef(PluginContractModel):
    kind: ResourceKind
    id: Identifier
    region: Identifier


class ResourceBinding(PluginContractModel):
    id: Identifier
    connection_ref: Identifier
    resource: ResourceRef
    required: bool = Field(default=True, strict=True)


class RetrievalPolicy(PluginContractModel):
    mode: Literal["tool"] = "tool"
    top_k: int = Field(default=5, ge=1, le=100, strict=True)
    max_chars: int = Field(default=16000, ge=1, le=100000, strict=True)
    custom_instruction: str = Field(default="", max_length=4000)


class SelectedSkill(PluginContractModel):
    skill_id: Identifier
    version_id: Identifier
    content_hash: Digest


class ResourceConfig(PluginContractModel):
    schema_version: Literal[1] = 1
    binding: ResourceBinding
    retrieval: RetrievalPolicy | None = None
    # Additional dataset IDs for multi-knowledge-base within a single binding.
    # Only valid for knowledge-base bindings; primary dataset is binding.resource.id.
    additional_dataset_ids: tuple[Identifier, ...] = Field(default=(), max_length=9)
    # Per-dataset retrieval policies for additional datasets.
    additional_retrievals: dict[str, RetrievalPolicy] = Field(default_factory=dict)
    selection_mode: Literal["pinned", "discovery"] | None = None
    selected_skills: tuple[SelectedSkill, ...] = ()
    include_public: bool = Field(default=False, strict=True)
    execution_mode: Literal["outer-agent", "isolated"] | None = None

    @field_validator("schema_version", mode="before")
    @classmethod
    def strict_schema_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("schemaVersion must be an integer")
        return value

    @model_validator(mode="after")
    def validate_resource_policy(self) -> ResourceConfig:
        kind = self.binding.resource.kind
        if kind != "knowledge-base" and self.retrieval is not None:
            raise ValueError("retrieval is only valid for knowledge-base bindings")
        if kind != "knowledge-base" and (self.additional_dataset_ids or self.additional_retrievals):
            raise ValueError("additional_dataset_ids is only valid for knowledge-base bindings")
        if kind == "knowledge-base":
            all_ids = [self.binding.resource.id, *self.additional_dataset_ids]
            if len(all_ids) != len(set(all_ids)):
                raise ValueError("additional_dataset_ids must not duplicate the primary dataset id")
            extra_keys = set(self.additional_retrievals) - set(self.additional_dataset_ids)
            if extra_keys:
                raise ValueError("additional_retrievals keys must match additional_dataset_ids")
        if kind != "skill-space":
            if (
                self.selection_mode is not None
                or self.selected_skills
                or self.include_public
                or self.execution_mode is not None
            ):
                raise ValueError("Skill policies require a skill-space binding")
        else:
            identities = [skill.skill_id for skill in self.selected_skills]
            if len(identities) != len(set(identities)):
                raise ValueError("a Skill may only be selected once")
            if self.selection_mode == "discovery" and self.selected_skills:
                raise ValueError("discovery cannot declare pinned selectedSkills")
        return self

    def canonical_bytes(self) -> bytes:
        """Normalize omitted defaults before hashing; lists are immutable tuples."""
        data = self.model_dump(by_alias=True, mode="json", exclude_none=True)
        if self.binding.resource.kind == "knowledge-base":
            data["retrieval"] = (self.retrieval or RetrievalPolicy()).model_dump(by_alias=True)
            # Pop multi-dataset fields that model_dump includes as defaults
            # (empty tuple / empty dict are not None, so exclude_none won't strip them).
            # Only add them back when non-default to preserve digest stability for
            # existing single-KB configs.
            data.pop("additionalDatasetIds", None)
            data.pop("additionalRetrievals", None)
            if self.additional_dataset_ids:
                data["additionalDatasetIds"] = list(self.additional_dataset_ids)
            if self.additional_retrievals:
                data["additionalRetrievals"] = {
                    key: policy.model_dump(by_alias=True)
                    for key, policy in self.additional_retrievals.items()
                }
        if self.binding.resource.kind == "skill-space":
            data["selectionMode"] = self.selection_mode or "pinned"
            data["executionMode"] = self.execution_mode or "outer-agent"
        return json.dumps(
            data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")

    @property
    def digest(self) -> str:
        return "sha256:" + hashlib.sha256(self.canonical_bytes()).hexdigest()



def collect_dataset_instructions(config: ResourceConfig) -> dict[str, str]:
    """Collect per-dataset custom instructions from retrieval + additional_retrievals."""
    instructions = {}
    if config.retrieval and config.retrieval.custom_instruction:
        instructions[config.binding.resource.id] = config.retrieval.custom_instruction
    for ds_id, policy in config.additional_retrievals.items():
        if policy and policy.custom_instruction:
            instructions[ds_id] = policy.custom_instruction
    return instructions

def validate_resource_bindings(configs: tuple[ResourceConfig, ...]) -> None:
    """Validate resource binding uniqueness and per-kind cardinality."""
    ids = [config.binding.id for config in configs]
    kinds = [config.binding.resource.kind for config in configs]
    if len(ids) != len(set(ids)):
        raise ValueError("resource binding IDs must be unique within an Agent")
    kb_count = sum(1 for kind in kinds if kind == "knowledge-base")
    if kb_count > 10:
        raise ValueError("at most 10 knowledge-base bindings are supported per Agent")
    non_kb_kinds = [kind for kind in kinds if kind != "knowledge-base"]
    if len(non_kb_kinds) != len(set(non_kb_kinds)):
        raise ValueError("only one resource binding of each non-knowledge-base kind is supported")


class InvocationIdentity(PluginContractModel):
    """Resolved by the trusted host, never taken from model tool arguments.

    Resource credentials and the human whose memories are accessed need not
    represent the same principal. A worker activation belongs to one identity.
    """

    tenant_ref: Identifier
    resource_principal_ref: Identifier
    actor_ref: Identifier
    memory_subject_ref: Identifier
    agent_id: Identifier
    session_ref: Identifier

    def memory_partition(self, resource: ResourceRef) -> str:
        """Stable across sessions/activations; account and resource remain isolated."""
        if resource.kind != "memory-instance":
            raise ValueError("memory partition requires a memory-instance")
        parts = [
            "memory-partition/v1",
            self.tenant_ref,
            self.resource_principal_ref,
            resource.kind,
            resource.id,
            resource.region,
            self.agent_id,
            self.memory_subject_ref,
        ]
        encoded = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()
        # AICP AgentUserId accepts at most 64 characters. Keep the versioned
        # prefix and 240 bits of the partition digest inside that wire limit.
        return "mp1-" + hashlib.sha256(encoded).hexdigest()[:60]
