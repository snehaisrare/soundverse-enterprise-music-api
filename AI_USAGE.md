# AI Usage Disclosure

In accordance with engineering transparency guidelines, AI tools (Gemini / LLM coding assistants) were used during the development of this project in the following capacity:

* **Architecture & Edge-Case Brainstorming:** Used to review multi-tenant concurrency edge cases (parallel slot race conditions, idempotency key semantics, and webhook replay protection).
* **Boilerplate & Test Scaffolding:** Assisted in drafting repetitive HTML/CSS dashboard templates, FastAPI Pydantic schemas, and parameterized `pytest` test cases for the 14 acceptance scenarios.
* **Documentation & Walkthrough Preparation:** Helped structure `README.md`, `DECISIONS.md`, and the demo script outline.

All core business logic, database schema design, security validations, and test executions were reviewed, tested, and verified directly by me.