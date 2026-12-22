import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import lru_cache
from html import escape
from os import PathLike as PathLike_
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, Optional, TypeAlias, Union, get_args

import sqlalchemy as sqla
from annotated_types import DocInfo, Ge, Gt, Le, MaxLen, MinLen, doc
from pydantic import (
    AfterValidator,
    AnyUrl,
    BeforeValidator,
    PlainSerializer,
    TypeAdapter,
    ValidationError,
)
from slugify import slugify
from sqlalchemy import Case, ColumnElement, case
from sqlmodel import Field

if TYPE_CHECKING:
    from sciop.models import Account

USERNAME_PATTERN = re.compile(r"^[\w-]+$")
"""Only word characters and hyphens"""


def _validate_username(username: str) -> str:
    assert USERNAME_PATTERN.fullmatch(
        username
    ), f"{username} is not a valid username, must match {USERNAME_PATTERN.pattern}"
    return username


def _validate_no_traversal(path: PathLike_) -> PathLike_:
    posix = Path(path).as_posix()
    assert "/" not in posix, "Filesystem paths cannot have path separators in them"
    return path


def _delta_from_minutes(minutes: int | timedelta) -> timedelta:
    if isinstance(minutes, (int, float)):
        minutes = timedelta(minutes=minutes)
    return minutes


def _minutes_from_delta(delta: timedelta) -> int:
    return int(delta.total_seconds() / 60)


IDField: TypeAlias = Optional[Annotated[int, Gt(0)]]
"""An >0 integer to be used as a db ID"""
EscapedStr: TypeAlias = Annotated[str, AfterValidator(escape)]
"""String that has been html-escaped"""
SlugStr: TypeAlias = Annotated[str, AfterValidator(slugify)]
"""A slufified string, with only lowercase letters and hyphens"""
AnyUrlTypeAdapter = TypeAdapter(AnyUrl)
MaxLenURL = Annotated[
    str, MaxLen(2048), AfterValidator(lambda url: str(AnyUrlTypeAdapter.validate_python(url)))
]
"""URL that is at most 2048 characters long"""
HTTPStatusCode = Annotated[int, Ge(100), Le(599)]
"""An HTTP response status code"""
PathLike = Annotated[PathLike_[str], AfterValidator(lambda x: Path(x).as_posix())]
"""Path-like string, as a POSIX path"""
FileName = Annotated[str, AfterValidator(_validate_no_traversal)]
"""A filename that can't ascend above its current directory"""
UTCDateTime = Annotated[datetime, AfterValidator(lambda x: x.replace(tzinfo=UTC))]
"""
Datetime object that is cast to UTC

# although this does not get applied when models are reloaded,
# as it seems like values are populated by assignment, and we have validate_assignment=False
"""
DeltaMinutes = Annotated[
    timedelta, BeforeValidator(_delta_from_minutes), PlainSerializer(_minutes_from_delta)
]
"""
Serializable timedeltas from (integer) minutes.
"""


def _username_col() -> sqla.Column:
    return sqla.Column(
        sqla.String(64, collation="NOCASE"),
        index=False,  # unique creates an internal index
        nullable=False,
        unique=True,
    )


def _extract_username(val: Union[str, "Account"]) -> str:
    from sciop.models import Account

    if isinstance(val, Account):
        return val.username
    return val


UsernameStr: TypeAlias = Annotated[
    str,
    Field(..., regex=USERNAME_PATTERN.pattern, sa_column=_username_col()),
    MinLen(1),
    MaxLen(64),
    # Need a specific functional validator because sqlmodel regex validation is busted
    BeforeValidator(_extract_username),
    AfterValidator(_validate_username),
]
"""Allowable usernames"""


class SortableStrEnum(StrEnum):
    """StrEnum that can declare its sort order for an order_by statement"""

    __sort_order__: dict[str, int] | None = None
    """
    Specify an explicit sort order, 
    rather than using the implicit ordering of member declaration 

    Examples:

        {
            "value_1": 0,
            "value_3": 2,
            "value_2": 1
        }
    """

    @classmethod
    def case_statement(cls, col: ColumnElement) -> Case:
        """
        Case statement to be used with an order_by statement

        Examples:

            order_by(MyEnum.case_statement(MyModel.my_enum))

        """
        order = cls.__sort_order__
        if order is None:
            order = {v: idx for idx, v in enumerate(cls.__members__.values())}
        return case(order, value=col)


class AccessType(StrEnum):
    """How an item is allowed to be accessed"""

    unknown = "unknown"
    """idk"""
    public = "public"
    """Can be accessed by anyone"""
    registration = "registration"
    """Requires at least some account to be created"""
    paywalled = "paywalled"
    """Requires payment"""
    proprietary = "proprietary"
    """Specific access must be granted, if it is at all"""


class Scarcity(StrEnum):
    """How abundant an item is copied, or how likely an item is to be recoverable"""

    unknown = "unknown"
    source_only: Annotated[str, "The dataset is likely to only exist at the canonical source"] = (
        "source_only"
    )
    external_unconfirmed: Annotated[
        str, "The dataset likely has external backups, but their location is unknown"
    ] = "external_unconfirmed"
    external_confirmed: Annotated[
        str, "The dataset is known to have readily available external sources"
    ] = "external_confirmed"
    uploaded: Annotated[str, "The dataset has been uploaded to sciop"] = "uploaded"


class ScrapeStatus(StrEnum):
    """The progress in preserving an item"""

    unknown = "unknown"
    not_started = "not_started"
    in_progress = "in_progress"
    completed = "completed"


class SourceType(StrEnum):
    """What form the current item is accessible in"""

    unknown = "unknown"
    web = "web"
    http = "http"
    ftp = "ftp"
    s3 = "s3"
    bittorrent = "bittorrent"


class Threat(SortableStrEnum):
    """
    How likely something is to become unavailable at its original source,
    or whether there are likely to be barriers to freely accessing it.
    """

    unknown: Annotated[str, "Threat is unknown"] = "unknown"
    indefinite: Annotated[str, "Baseline threat level, no clear time or threat of removal"] = (
        "indefinite"
    )
    watchlist: Annotated[
        str,
        (
            "Content is at risk by its nature, either the topic or publisher, "
            "but no specific threat has been made"
        ),
    ] = "watchlist"
    endangered: Annotated[
        str,
        (
            "This item in particular is likely to be removed soon, but takedown has not been "
            "issued. This item should be preserved pre-emptively if no higher-threat items exist."
        ),
    ] = "endangered"
    takedown_issued: Annotated[
        str,
        (
            "This item has had a specific takedown notice issued for it, "
            "and must be preserved immediately"
        ),
    ] = "takedown_issued"
    extinct: Annotated[str, "Threat has been realized, source no longer exists"] = "extinct"


class InputType(StrEnum):
    """The input type to render for a model field when used in a form"""

    input = "input"
    select = "select"
    textarea = "textarea"
    tokens = "tokens"
    model_list = "model_list"
    none = "none"


class FilterType(StrEnum):
    """How a given model field should be filtered"""

    tokens = "tokens"
    checkboxes = "checkboxes"
    """select one of a discrete list of options"""
    range = "range"
    """numerical min/max range"""


class StringDisplayType(StrEnum):
    """How a string should be displayed"""

    default = "default"
    """Unchanged!"""
    size = "size"
    """As a file size"""


ARK_PATTERN = r"^\S*ark:\S+"
"""
Entirely incomplete pattern just to recognize ark vs not ark
See: https://arks.org/specs/
"""

DOI_PATTERN = r"^10\.\d{3,9}\/[-._;()/:A-Za-z0-9]+$"
"""
https://www.crossref.org/blog/dois-and-matching-regular-expressions/
"""

ISNI_PATTERN = r"^[0-9]{15}[0-9X]$"
ISSN_PATTERN = r"^[0-9]{4}-[0-9]{3}[0-9X]$"
QID_PATTERN = r"^Q\d+$"


def _strip_doi_prefix(val: str) -> str:
    val = val.strip()
    val = re.sub(r"^https?://(:?dx\.)?doi\.org/", "", val)
    val = re.sub(r"^doi:[/]{,2}", "", val)
    return val


ARK_TYPE: TypeAlias = Annotated[str, Field(regex=ARK_PATTERN)]
DOI_TYPE: TypeAlias = Annotated[str, BeforeValidator(_strip_doi_prefix), Field(regex=DOI_PATTERN)]
ISNI_TYPE: TypeAlias = Annotated[str, Field(regex=ISNI_PATTERN)]
ISSN_TYPE: TypeAlias = Annotated[str, Field(regex=ISSN_PATTERN)]
QID_TYPE: TypeAlias = Annotated[str, Field(regex=QID_PATTERN)]


class ExternalIdentifierType(StrEnum):
    """Recognized external and persistent identifiers"""

    ark: Annotated[ARK_TYPE, "Archival Resource Key"] = "ark"
    cid: Annotated[str, "IPFS/IPLD Content Identifier"] = "cid"
    doi: Annotated[DOI_TYPE, "Digital Object Identifier"] = "doi"
    isni: Annotated[ISNI_TYPE, "International Standard Name Identifier "] = "isni"
    isbn: Annotated[str, "International Standard Book Number"] = "isbn"
    issn: Annotated[ISSN_TYPE, "International Standard Serial Number"] = "issn"
    purl: Annotated[AnyUrl, "Persistent Uniform Resource Locator"] = "purl"
    qid: Annotated[QID_TYPE, "Wikidata Identifier"] = "qid"
    rrid: Annotated[str, "Research Resource Identifier"] = "rrid"
    urn: Annotated[str, "Uniform Resource Name"] = "urn"
    uri: Annotated[str, "Uniform Resource Identifier"] = "uri"
    orcid: Annotated[str, "Open Researcher and Contributor ID"] = "orcid"


RDFSuffixType: TypeAlias = Literal["ttl", "rdf", "nt", "json"]
suffix_to_ctype = {
    "html": "text/html",
    "xhtml": "application/xhtml+xml",
    "rss": "application/rss+xml",
    "ttl": "text/turtle",
    "rdf": "application/rdf+xml",
    "nt": "application/n-triples",
    "json": "application/ld+json",
}
ctype_to_suffix = {v: k for k, v in suffix_to_ctype.items()}


class Scopes(StrEnum):
    """Account Permissions"""

    submit: Annotated[str, doc("Create new datasets without review")] = "submit"
    upload: Annotated[str, doc("Upload new torrents and create new webseeds without review")] = (
        "upload"
    )
    review: Annotated[
        str,
        doc("""
            Base moderator permissions. Reviewers can
            
                - See unapproved datasets, uploads, webseeds, and other items\n
                - Approve or deny pending items\n
                - Resolve reports, hiding or removing items\n
                - Edit items that do not belong to them
            """),
    ] = "review"
    admin: Annotated[
        str,
        doc("""
            Administrate the instance. 
            Admin accounts have all other scopes except root, and are additionally able to 
            
                - Suspend accounts *except* other admins or roots
                - Grant and remove permission scopes *except* for admin and root
                - Resolve reports against accounts by suspending them
                - View the audit log of moderation actions
            """),
    ] = "admin"
    root: Annotated[
        str,
        doc("""
            All permissions.
            Separating "root" from "admin" is intended to make `admin` easier to grant,
            where admins are limited from staging a coup and demoting other admins.
            There should be a very small number of `root` accounts,
            and their primary role is to create and demote other `admin` accounts.
            Roots have all other scopes, and have the additionally able to

                - Create new `admin` accounts
                - Suspend `admin` accounts
            """),
    ] = "root"


@dataclass(frozen=True)
class Scoped:
    """
    Extra constraints on a field that depend on the scopes of the account making a request.

    ``limits`` maps a scope to the ``annotated_types`` constraints (like ``MaxLen``)
    for accounts with that scope. Scopes are checked in order and the first one
    the account has is used. ``None`` is for accounts with none of them.

    The field's own constraints still apply to everyone and are checked first,
    so keep them as the ceiling.

    Validation alone doesn't know which account is making the request,
    so routes enforce these with :func:`sciop.api.deps.check_scoped_limits`.

    Examples:
        At most 512 items, unless the account has the upload scope::

            Scoped({Scopes.upload: (), None: (MaxLen(512),)})
    """

    limits: dict[Optional[Scopes], tuple[Any, ...]]

    def for_account(self, account: "Account") -> tuple[Optional[Scopes], tuple[Any, ...]]:
        """The scope that applies to an account, and its constraints"""
        for scope, constraints in self.limits.items():
            if scope is not None and account.has_scope(scope):
                return scope, constraints
        return None, self.limits.get(None, ())

    def errors(self, value: Any, account: "Account") -> list[dict]:
        """
        Pydantic-style errors for a value under the constraints that apply to an account,
        or an empty list if the value is valid.
        """
        scope, constraints = self.for_account(account)
        if not constraints:
            return []
        try:
            self._adapter(type(value), constraints).validate_python(value)
        except ValidationError as e:
            other_scopes = [s for s in self.limits if s is not None]
            if scope is not None:
                who = f", for accounts with {scope} permissions"
            elif other_scopes:
                who = f", for accounts without {' or '.join(other_scopes)} permissions"
            else:
                who = ""
            return [
                {"type": err["type"], "loc": list(err["loc"]), "msg": err["msg"] + who}
                for err in e.errors(include_url=False)
            ]
        return []

    @staticmethod
    @lru_cache
    def _adapter(type_: type, constraints: tuple[Any, ...]) -> TypeAdapter:
        # validate against the plain type, so only the scoped constraints are checked,
        # and not e.g. every item in a list again
        return TypeAdapter(Annotated[type_, *constraints])


class ReportType(StrEnum):
    rules: Annotated[str, doc("This item breaks one or more instance rules")] = "rules"
    spam: Annotated[str, doc("Automated behavior, comments, uploads, etc.")] = "spam"
    malicious: Annotated[
        str,
        doc(
            "This item contains malicious software, "
            "or otherwise is intended to damage the recipient's system."
        ),
    ] = "malicious"
    fake: Annotated[
        str, doc("Contents of item are not as described, but not apparently malicious.")
    ] = "fake"
    incorrect: Annotated[
        str,
        doc(
            "Contents of item are as described and not apparently malicious, "
            "but are incorrect, incomplete, broken, etc."
        ),
    ] = "incorrect"
    duplicate: Annotated[
        str,
        doc(
            "Item is an identical duplicate of another item. "
            "Please provide a link to the duplicated item in the comment."
        ),
    ] = "duplicate"
    other: Annotated[str, doc("Any other reason that doesn't fit the other report types")] = "other"

    @property
    def description(self) -> str:
        """Description to display in frontend"""
        desc: list[DocInfo] = [
            d for d in get_args(self.__annotations__[self.value]) if isinstance(d, DocInfo)
        ]
        if not desc:
            return ""
        return desc[0].documentation


class ModerationAction(StrEnum):
    request = "request"
    """Request some permission or action"""
    approve = "approve"
    """Approve a request - e.g. a dataset or upload request"""
    unapprove = "unapprove"
    """Unapprove an already accepted request - e.g. a dataset or upload request"""
    deny = "deny"
    """Deny a request, as above"""
    report = "report"
    """Report an item"""
    add_scope = "add_scope"
    """Add, e.g. a scope to an account"""
    remove_scope = "remove_scope"
    """Remove an item - a dataset, upload, account scope etc."""
    dismiss = "dismiss"
    """Dismiss a report without action"""
    trust = "trust"
    """Increment trust value"""
    distrust = "distrust"
    """Decrement trust value"""
    suspend = "suspend"
    """Suspend an account"""
    suspend_remove = "suspend_remove"
    """Suspend an account and remove all its associated content"""
    restore = "restore"
    """Restore a suspended account"""
    remove = "remove"
    """Remove an item"""
    hide = "hide"
    """Hide an item"""


class ReportAction(StrEnum):
    """
    Can't subset an enum,
    so this is a manual subset of moderation actions that apply to report resolutions.
    """

    dismiss: Annotated[str, doc("Dismiss a report, taking no action.")] = "dismiss"
    hide: Annotated[
        str,
        doc(
            "Hide an item by marking it as unapproved. The item is retained, "
            "but is only visible to moderators and the creator. "
            "This returns the item to the moderation queue, "
            "and is usually used when some change is needed but the item is otherwise salvageable."
        ),
    ] = "hide"
    remove: Annotated[str, doc("Permanently remove an item, upholding the report.")] = "remove"
    suspend: Annotated[
        str,
        doc(
            "Suspend the reported account or the account that created the reported item. "
            "If the report was for an item, that item will also be removed, "
            "but an account's other created items will remain unchanged."
        ),
    ] = "suspend"
    suspend_remove: Annotated[
        str, doc("Suspend the account AND remove all items created by this account.")
    ] = "suspend_remove"

    @classmethod
    def get_base_action(self, action: str) -> ModerationAction:
        return ModerationAction.__members__[action]
