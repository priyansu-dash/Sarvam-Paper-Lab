"""add paper_chunks (RAG index) and papers.indexed

Revision ID: a7c3e9d41f20
Revises: 58d21d1c2b30
Create Date: 2026-12-08 10:00:00.000000
"""
from alembic import op
import sqlalchemy as sa


revision = 'a7c3e9d41f20'
down_revision = '58d21d1c2b30'
branch_labels = None
depends_on = None

EMBED_DIM = 384


def upgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        from pgvector.sqlalchemy import Vector
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")
        embedding_type = Vector(EMBED_DIM)
    else:
        embedding_type = sa.LargeBinary()

    op.create_table('paper_chunks',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('paper_id', sa.String(length=32), nullable=False),
    sa.Column('ord', sa.Integer(), nullable=False),
    sa.Column('heading', sa.String(length=255), nullable=True),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('embedding', embedding_type, nullable=False),
    sa.ForeignKeyConstraint(['paper_id'], ['papers.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_paper_chunks_paper_id'), 'paper_chunks', ['paper_id'], unique=False)
    with op.batch_alter_table('papers', schema=None) as batch_op:
        batch_op.add_column(sa.Column('indexed', sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade() -> None:
    with op.batch_alter_table('papers', schema=None) as batch_op:
        batch_op.drop_column('indexed')
    op.drop_index(op.f('ix_paper_chunks_paper_id'), table_name='paper_chunks')
    op.drop_table('paper_chunks')
