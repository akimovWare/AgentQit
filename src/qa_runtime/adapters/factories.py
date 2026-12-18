"""Load a built-in adapter only for an operation that actually uses its port."""

from __future__ import annotations

from dataclasses import dataclass

from qa_runtime.dependencies import require_extra
from qa_runtime.models import Profile
from qa_runtime.ports.credentials import CredentialSource
from qa_runtime.ports.database import DatabasePort
from qa_runtime.ports.http import HttpPort
from qa_runtime.ports.kafka import KafkaPort
from qa_runtime.ports.kubernetes import KubernetesPort
from qa_runtime.ports.s3 import S3Port
from qa_runtime.ports.tls import TlsProvider
from qa_runtime.security import SecretRedactor


@dataclass(frozen=True, slots=True)
class TransportFactory:
    profile: Profile
    credentials: CredentialSource
    redactor: SecretRedactor
    tls: TlsProvider

    def http(self) -> HttpPort:
        from qa_runtime.adapters.httpx import HttpxAdapter

        return HttpxAdapter(tls_provider=self.tls, preserve_response_decimals=self.profile.http_response_decimals)

    def database(self) -> DatabasePort:
        with require_extra("postgres"):
            from qa_runtime.adapters.postgres import AsyncpgAdapter

        return AsyncpgAdapter(self.profile.databases, self.credentials, self.redactor, tls_provider=self.tls)

    def kafka(self) -> KafkaPort:
        with require_extra("kafka"):
            from qa_runtime.adapters.kafka import AioKafkaAdapter

        return AioKafkaAdapter(self.profile.kafka, self.credentials, self.redactor, tls_provider=self.tls)

    def s3(self) -> S3Port:
        with require_extra("s3"):
            from qa_runtime.adapters.s3 import S3Adapter

        return S3Adapter(self.profile.s3, self.credentials, tls_provider=self.tls, redactor=self.redactor)

    def kubernetes(self) -> KubernetesPort:
        from qa_runtime.adapters.kubernetes import KubectlAdapter

        return KubectlAdapter(self.profile.kubernetes)
