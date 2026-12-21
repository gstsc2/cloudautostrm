from sqlalchemy import Float, Text
from sqlalchemy.dialects import mysql
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import DeclarativeBase

from app.core.crypto import attach_orm_decrypt_audit


# SQLite REAL already stores double precision. MySQL FLOAT cannot represent second-scale leases.
EPOCH_SECONDS = Float().with_variant(mysql.DOUBLE(asdecimal=False), "mysql")


class Base(DeclarativeBase):
    pass


attach_orm_decrypt_audit(Base)


@compiles(Text, "mysql")
def _text_as_longtext(type_, compiler, **kw):
    return "LONGTEXT"


import app.models
