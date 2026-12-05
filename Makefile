.PHONY: install run test test-task2 test-against-compose test-task2-against-compose \
        seed seed-legacy legacy-fixture walkthrough-legacy compose-up compose-down logs \
        clean clean-data

install:
	python3 -m pip install -r requirements.txt

run:
	python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

# 原有 93 项断言（自启临时库）
test:
	python3 tests/e2e_check.py

# 任务二新增 115 项断言（自启：先构造旧库错账临时库再启动）
test-task2:
	python3 tests/e2e_task2.py

test-against-compose:
	BASE_URL=http://127.0.0.1:8000 python3 tests/e2e_check.py

test-task2-against-compose:
	BASE_URL=http://127.0.0.1:8000 python3 tests/e2e_task2.py

seed:
	python3 scripts/seed_demo.py

# 构造确定性的旧库错账样例到 data/legacy_wrong.db
legacy-fixture:
	python3 scripts/build_legacy_fixture.py data/legacy_wrong.db

# 对已启动（DB_PATH 指向旧库）的服务做查账走查
walkthrough-legacy:
	python3 scripts/walkthrough_legacy.py

compose-up:
	docker compose up --build

compose-down:
	docker compose down

logs:
	docker compose logs -f card-return

clean:
	rm -rf __pycache__ app/__pycache__ tests/__pycache__ scripts/__pycache__ .pytest_cache

# 仅在确需丢弃运行期数据库时使用（随仓 data/cards.db 是旧库错账演示原件）
clean-data:
	rm -f data/cards.db data/cards.db-wal data/cards.db-shm data/legacy_wrong.db \
	      data/legacy_wrong.db-wal data/legacy_wrong.db-shm
