import re

import pytest

from ol_infrastructure.lib.vault import postgres_role_statements

REASSIGN = re.compile(r'REASSIGN OWNED BY "\{\{name\}\}" TO "?(?P<target>[\w${}]+)"?;')


@pytest.mark.parametrize("role", sorted(postgres_role_statements))
def test_revoke_grants_user_to_reassign_target_first(role: str) -> None:
    """REASSIGN OWNED fails unless the role running it has the user's privileges.

    Vault's connection user runs it under SET ROLE <target>, so the user has to be
    granted to <target> earlier in the revocation, or every revoke for this role
    fails with "permission denied to reassign objects" and leaves the user behind.
    """
    revoke = [
        statement.substitute(app_name="app")
        for statement in postgres_role_statements[role]["revoke"]
    ]
    reassign_index, target = next(
        (index, match["target"])
        for index, statement in enumerate(revoke)
        if (match := REASSIGN.search(statement))
    )

    assert (
        f'GRANT "{{{{name}}}}" TO {target} WITH ADMIN OPTION;'
        in (revoke[:reassign_index])
    )
