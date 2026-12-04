from alembic import context
from sqlalchemy import create_engine
from digital_twin.database import db_url
from digital_twin.models import Base

if context.is_offline_mode():
    context.configure(url='postgresql://',target_metadata=Base.metadata,literal_binds=True,dialect_opts={'paramstyle':'named'})
    with context.begin_transaction():context.run_migrations()
else:
    engine=create_engine(db_url())
    with engine.connect() as connection:
        context.configure(connection=connection,target_metadata=Base.metadata,compare_type=True)
        with context.begin_transaction():context.run_migrations()
    engine.dispose()
