"""Frozen SQLite contract helpers for revision 0005."""

import sqlalchemy as sa


def integer(name, *, nullable=False, default=None, primary_key=False):
    return sa.Column(name, sa.Integer, nullable=nullable, server_default=default, primary_key=primary_key)


def text(name, *, nullable=False):
    return sa.Column(name, sa.Text, nullable=nullable)


def json_column(name, *, nullable=False):
    return sa.Column(name, sa.JSON(none_as_null=True), nullable=nullable)


def check(expression, name):
    return sa.CheckConstraint(expression, name=name)


def typed_int(name, *, nullable=False):
    expr = f"typeof({name}) = 'integer'"
    return f"({name} IS NULL OR {expr})" if nullable else expr


def nonblank(name):
    return f"typeof({name})='text' AND length(trim({name}))>0"


def json_object(name, *, nullable=False, kind="object"):
    expr = f"CASE WHEN json_valid({name}) THEN json_type({name})='{kind}' ELSE 0 END"
    return f"({name} IS NULL OR ({expr}))" if nullable else expr


def uuid_check(name, *, nullable=False):
    expr = (f"typeof({name})='text' AND length({name})=36 AND {name}=lower({name}) "
            f"AND substr({name},9,1)='-' AND substr({name},14,1)='-' "
            f"AND substr({name},19,1)='-' AND substr({name},24,1)='-' "
            f"AND length(replace({name},'-',''))=32 "
            f"AND replace({name},'-','') NOT GLOB '*[^0-9a-f]*'")
    return f"({name} IS NULL OR ({expr}))" if nullable else expr


def fk(columns, targets):
    return sa.ForeignKeyConstraint(columns, targets, ondelete="RESTRICT")


def integer_checks(*names):
    return [check(typed_int(n), "ck_" + n + "_integer") for n in names]
