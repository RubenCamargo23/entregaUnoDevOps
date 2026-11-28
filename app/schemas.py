from marshmallow import EXCLUDE, Schema, ValidationError, fields, pre_load, validate

from app.models import Blacklist, ma


def sin_byte_nulo(value):
    # PostgreSQL no admite el carácter NUL (0x00); sin esta validación la API respondía 500 (detectado con New Relic)
    if value is not None and "\x00" in value:
        raise ValidationError("No puede contener el caracter nulo (0x00).")


class BlacklistCreateSchema(Schema):
    """Valida el cuerpo del POST /blacklists."""

    class Meta:
        unknown = EXCLUDE

    email = fields.Email(required=True, validate=[validate.Length(max=255), sin_byte_nulo])
    app_uuid = fields.UUID(required=True)
    blocked_reason = fields.String(load_default=None, allow_none=True,
                                   validate=[validate.Length(max=255), sin_byte_nulo])

    @pre_load
    def normalize(self, data, **kwargs):
        if isinstance(data, dict) and isinstance(data.get("email"), str):
            data = {**data, "email": data["email"].strip().lower()}
        return data


class BlacklistSchema(ma.SQLAlchemyAutoSchema):
    class Meta:
        model = Blacklist
        load_instance = False


blacklist_create_schema = BlacklistCreateSchema()
blacklist_schema = BlacklistSchema()
