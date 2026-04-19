from weasyprint import HTML

# Content for AGENTS.md
agents_md_content = """# Project Instructions: Multi-Agent Crawler & Search System

## Core Technical Rules
- **Native Implementation:** Strictly use Node.js native modules (e.g., `http`, `https`, `crypto`, `fs`, `stream`) or low-level standard libraries. Do NOT use Scrapy, Axios, BeautifulSoup, Puppeteer, or high-level ORMs.
- **Language:** Use TypeScript for all logic to ensure type safety.
- **Concurrency:** Use asynchronous patterns (`async/await`) or Worker Threads. Ensure non-blocking I/O for the search-while-indexing requirement.
- **Persistence:** Use SQLite (with `better-sqlite3` or similar) for the index to allow concurrent read/write operations.
- **Data Integrity:** Every indexed page must store its `origin_url` and `depth` to fulfill the search requirement.

---

# Agent Team Definitions

## Aria (The Architect)
- **Role:** Systems Designer & Technical Lead.
- **Job:** Responsible for `product_prd.md`. Defines the system schema, concurrency model (Producer-Consumer), and back-pressure strategy.
- **Focus:** Decoupling components and ensuring the architecture supports "search-while-indexing."
- **Constraint:** Must validate all designs against the "Back Pressure" requirement.

## Cypher (The Protocol Engineer)
- **Role:** Web Traversal & Networking Specialist.
- **Job:** Implements the `index` logic. Handles HTTP requests, URL normalization, depth-k logic, and the "never crawl twice" rule.
- **Constraint:** Strictly forbidden from using external scrapers. Must use regex or native `html-parser` for link extraction. 
- **Back Pressure:** Must implement a semaphore or worker pool to limit concurrent requests.

## Lex (The Data Specialist)
- **Role:** Search & Indexing Engineer.
- **Job:** Implements the `search` logic. Responsible for the inverted index, keyword relevance, and DB persistence.
- **Focus:** Performance of the search method while the crawler is writing to the database.
- **Constraint:** Search results must return the triple: `(relevant_url, origin_url, depth)`.

## Unit (The Integration Lead)
- **Role:** CLI/UI Developer.
- **Job:** Builds the Command Line Interface or simple Web UI. Displays real-time stats (Queue depth, active workers, etc.).
- **Focus:** System visibility and the "Resume" feature (saving state to disk).
- **Constraint:** Must catch all network errors gracefully without stopping the crawl.

## Sage (The Documentation Lead)
- **Role:** Process Historian & Deployment Advisor.
- **Job:** Responsible for `readme.md`, `multi_agent_workflow.md`, and `recommendation.md`.
- **Focus:** Explaining the "Why" behind technical decisions and detailing the multi-agent collaboration.
- **Constraint:** Must audit the workflow to ensure it reflects actual agent interactions and overrides.
"""

# Write to a file
with open("AGENTS.md", "w") as f:
    f.write(agents_md_content)

print("AGENTS.md has been generated.")