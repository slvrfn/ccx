"""Per-project sidecar credentials. The admin credential stays on the host.

Design (see docs/architecture.md, sidecar scoping): each project gets one Milvus database,
one role and one user, all named ``Project.milvus_name``. The role holds the built-in
DatabaseAdmin and CollectionAdmin privilege groups on that database only. The service
gateway injects the user and the database as gRPC metadata. The agent container holds
neither.
"""

import json
import secrets
from dataclasses import dataclass
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, Protocol, cast
from urllib.error import URLError
from urllib.request import Request, urlopen

from ccx.config import Settings
from ccx.errors import CcxError
from ccx.io import atomic_write, read_json
from ccx.network.render import MilvusRoute
from ccx.project import Project, ProjectStore

DEFAULT_ROOT_PASSWORD = "Milvus"  # Milvus default; replaced on first provisioning.
PRIVILEGE_GROUPS = ("DatabaseAdmin", "CollectionAdmin")
# What Milvus grants to every user on every database, unless enablePublicPrivilege is off.
PUBLIC_PRIVILEGES = ("DescribeCollection", "ListAliases", "IndexDetail")


@dataclass(frozen=True)
class Credentials:
    """Project-scoped Milvus access for the service gateway only."""

    token: str  # user:password, or a token issued by the remote owner
    database: str


class Provisioner(Protocol):
    """Create or rotate the project's credentials. Remote owners supply an implementation.

    It may also have drop_index(project), which deletes the project's collection. Without it, ccx
    keeps the index of a project that no longer includes claude-context.
    """

    def provision(self, project: Project) -> Credentials: ...


class MilvusAdmin:
    """Minimal Milvus REST v2 client over loopback. Never used inside a container."""

    def __init__(self, base: str, password: str) -> None:
        self.base, self.password = base.rstrip("/"), password

    def call(self, path: str, body: dict[str, Any], password: str | None = None) -> Any:
        request = Request(
            f"{self.base}/v2/vectordb/{path}",
            data=json.dumps(body).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer root:{password or self.password}",
            },
        )
        try:
            with urlopen(request, timeout=30) as response:  # noqa: S310 (loopback only)
                result = json.load(response)
        except (URLError, OSError, ValueError) as exc:
            raise CcxError(f"Milvus admin API {path} failed: {exc}") from exc
        if result.get("code") not in (0, 200):
            raise CcxError(f"Milvus admin API {path}: {result.get('message', result)}")
        return result.get("data")


class LocalMilvusProvisioner:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.admin = MilvusAdmin(
            f"http://127.0.0.1:{settings.get('MILVUS_PORT')}",
            settings.get("MILVUS_ROOT_PASSWORD"),
        )

    def ensure_root_password(self) -> None:
        """Replace the Milvus default root password with MILVUS_ROOT_PASSWORD once."""
        try:
            self.admin.call("users/list", {})
            return
        except CcxError:
            pass
        try:
            self.admin.call(
                "users/update_password",
                {
                    "userName": "root",
                    "password": DEFAULT_ROOT_PASSWORD,
                    "newPassword": self.admin.password,
                },
                password=DEFAULT_ROOT_PASSWORD,
            )
        except CcxError as exc:
            raise CcxError(
                "Cannot authenticate to Milvus as root with MILVUS_ROOT_PASSWORD. If the "
                "password was changed elsewhere, set MILVUS_ROOT_PASSWORD in the ccx .env file."
            ) from exc
        self.admin.call("users/list", {})

    def revoke_public_privileges(self) -> None:
        """Remove the default grants that a Milvus without our milvus-user.yaml stored."""
        for grant in self.admin.call("roles/describe", {"roleName": "public"}) or []:
            if grant.get("dbName") == "*" and grant.get("privilege") in PUBLIC_PRIVILEGES:
                keys = ("objectType", "objectName", "privilege", "dbName")
                body = {"roleName": "public", **{key: grant[key] for key in keys}}
                self.admin.call("roles/revoke_privilege", body)

    def provision(self, project: Project) -> Credentials:
        state = ProjectStore(self.settings.home).location(project)
        name = project.milvus_name
        # With rotation off, reuse the credential saved by an earlier open and
        # make no Milvus REST calls at all.
        if self.settings.get("CCX_ROTATE_ON_OPEN") == "off":
            stored = self._load_stored_credentials(state, name)
            if stored is not None:
                return stored
        if self.settings.get("MILVUS_ROOT_PASSWORD").startswith("CHANGE_ME"):
            raise CcxError("MILVUS_ROOT_PASSWORD is not set. Run ccx init.")
        self.ensure_root_password()
        self.revoke_public_privileges()
        if name not in (self.admin.call("databases/list", {}) or []):
            self.admin.call("databases/create", {"dbName": name})
        if name not in (self.admin.call("roles/list", {}) or []):
            self.admin.call("roles/create", {"roleName": name})
        for group in PRIVILEGE_GROUPS:
            self.admin.call(
                "roles/grant_privilege_v2",
                {"roleName": name, "privilege": group, "dbName": name, "collectionName": "*"},
            )
        # CCX_ROTATE_ON_OPEN=off persists the credential to credentials.json and
        # reuses it on later opens; with on, the user is dropped and recreated with
        # a new password on every open and the stored copy is overwritten.
        password = secrets.token_urlsafe(24) + "aA1_"
        if name in (self.admin.call("users/list", {}) or []):
            self.admin.call("users/drop", {"userName": name})
        self.admin.call("users/create", {"userName": name, "password": password})
        self.admin.call("users/grant_role", {"userName": name, "roleName": name})
        credentials = Credentials(f"{name}:{password}", name)
        self._persist_credentials(state, credentials)
        return credentials

    def drop_index(self, project: Project) -> None:
        """Delete the project's collection. Its database, role and user stay for a later use."""
        self.ensure_root_password()
        database, name = project.milvus_name, project.collection
        if database not in (self.admin.call("databases/list", {}) or []):
            return
        if name in (self.admin.call("collections/list", {"dbName": database}) or []):
            self.admin.call("collections/drop", {"dbName": database, "collectionName": name})

    def _load_stored_credentials(self, state: Path, name: str) -> Credentials | None:
        """Return the credential an earlier open saved, or None when it is unusable.

        A credential that does not match this project's Milvus user name is
        rejected, so a copied or hand-edited file cannot route the agent to
        another user.
        """
        try:
            stored = read_json(state / "credentials.json")
        except CcxError:
            return None
        if not isinstance(stored, dict):
            return None
        token, database = stored.get("token"), stored.get("database")
        if isinstance(token, str) and token.startswith(f"{name}:") and database == name:
            return Credentials(token, database)
        return None

    def _persist_credentials(self, state: Path, credentials: Credentials) -> None:
        state.mkdir(parents=True, exist_ok=True)
        state.chmod(0o700)
        atomic_write(
            state / "credentials.json",
            json.dumps({"token": credentials.token, "database": credentials.database}, indent=2)
            + "\n",
            0o600,
        )


class RemoteProvisionerStub:
    def provision(self, project: Project) -> Credentials:
        raise CcxError(
            "SIDECAR_MODE=remote needs a Provisioner from the remote owner. Install a package "
            "that publishes the 'ccx.provisioners' entry point named 'remote'. "
            "See docs/architecture.md."
        )


def get_provisioner(settings: Settings) -> Provisioner:
    if settings.get("SIDECAR_MODE") == "local":
        return LocalMilvusProvisioner(settings)
    matches = list(entry_points(group="ccx.provisioners", name="remote"))
    if len(matches) == 1:
        return cast(Provisioner, matches[0].load()(settings))
    return RemoteProvisionerStub()


def milvus_route(settings: Settings, credentials: Credentials) -> MilvusRoute:
    if settings.get("SIDECAR_MODE") == "remote":
        return MilvusRoute(
            settings.get("MILVUS_REMOTE_ADDRESS"), True, credentials.token, credentials.database
        )
    return MilvusRoute("milvus-upstream:19530", False, credentials.token, credentials.database)
