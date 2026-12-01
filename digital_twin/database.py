import os
from sqlalchemy import create_engine, URL, event
from sqlalchemy.orm import sessionmaker


def db_url():
    if os.getenv('TWIN_DATABASE_URL'):return os.environ['TWIN_DATABASE_URL']
    return URL.create('postgresql+psycopg',username='twin',password=os.environ['TWIN_DB_PASSWORD'],host='twin-postgres',database='twin')


def make_factory(url=None):
    url=url or db_url()
    engine=create_engine(url,pool_pre_ping=True)
    if engine.dialect.name=='sqlite':
        @event.listens_for(engine,'connect')
        def foreign_keys(connection,record):connection.execute('PRAGMA foreign_keys=ON')
    return sessionmaker(engine,expire_on_commit=False)
