from shadowswap.db import connect_demo


def test_demo_database_can_store_and_read_an_integer():
    with connect_demo() as conn:
        assert conn.info.dbname == "shadowswap"
        assert conn.info.server_version >= 160000

        conn.execute("CREATE TEMP TABLE connection_check (amount integer NOT NULL)")
        conn.execute("INSERT INTO connection_check (amount) VALUES (%s)", (500,))
        conn.commit()

        row = conn.execute("SELECT amount FROM connection_check").fetchone()
        assert row == (500,)
