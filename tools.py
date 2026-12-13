
import requests

from langchain_community.tools import DuckDuckGoSearchResults
from langchain_core.tools import Tool


# 1. Initialize DuckDuckGo Search
search = DuckDuckGoSearchResults(
    output_format="list",
    max_results=4
)


def search_web(query):
    # Handle dictionary input from the agent
    if isinstance(query, dict):
        query = query.get("queries", query.get("query", ""))

    # Handle list input
    if isinstance(query, list):
        query = " ".join(str(item) for item in query)

    query = str(query).strip()

    if not query:
        return "No search query provided."

    try:
        results = search.invoke(query)

    except Exception as e:
        print(f"Web search error: {e!r}")
        return (
            f"Web search failed ({type(e).__name__}). "
            "No web results are available for this query."
        )

    lines = []

    for r in results:
        lines.append(
            f"Title: {r.get('title')}\n"
            f"URL: {r.get('link')}\n"
            f"Snippet: {r.get('snippet')}"
        )

    return "\n\n".join(lines) if lines else "No web results found."


# Initialize Web Search Tool
search_tool = Tool(
    name="search",
    func=search_web,
    description=(
        "Search the web for current information. "
        "Returns titles, URLs and snippets."
    )
)


# 2. Wikipedia Search Function
def search_wikipedia(query):

    url = "https://en.wikipedia.org/w/api.php"

    headers = {
        "User-Agent": "AIResearchAgent/1.0 (educational project)"
    }

    if isinstance(query, dict):
        query = query.get("query", query.get("queries", ""))

    if isinstance(query, list):
        query = " ".join(str(item) for item in query)

    query = str(query).strip()

    if not query:
        return "No Wikipedia search query provided."

    # Search Wikipedia
    try:
        search_response = requests.get(
            url,
            params={
                "action": "query",
                "list": "search",
                "srsearch": query,
                "format": "json"
            },
            headers=headers,
            timeout=20
        )

        search_response.raise_for_status()

        results = search_response.json()["query"]["search"]

    except (
        requests.exceptions.RequestException,
        KeyError,
        ValueError
    ) as e:
        print(f"Wikipedia search error: {e!r}")
        return (
            f"Wikipedia search failed ({type(e).__name__}). "
            "No Wikipedia results are available for this query."
        )

    if not results:
        return "No Wikipedia results found."

    output = []

    # Get information from the first 3 results
    for result in results[:3]:

        title = result["title"]

        try:
            page_response = requests.get(
                url,
                params={
                    "action": "query",
                    "prop": "extracts",
                    "explaintext": True,
                    "exintro": True,
                    "titles": title,
                    "format": "json"
                },
                headers=headers,
                timeout=20
            )

            page_response.raise_for_status()

            page_data = page_response.json()
            pages = page_data["query"]["pages"]

            page = next(iter(pages.values()))

        except (
            requests.exceptions.RequestException,
            KeyError,
            ValueError,
            StopIteration
        ) as e:
            print(f"Wikipedia page retrieval error ({title}): {e!r}")
            continue

        extract = page.get("extract", "No summary available.")

        page_url = (
            "https://en.wikipedia.org/wiki/"
            + title.replace(" ", "_")
        )

        output.append(
            f"Title: {title}\n"
            f"URL: {page_url}\n"
            f"Information: {extract[:1500]}"
        )

    if not output:
        return "Wikipedia pages could not be retrieved for this query."

    return "\n\n".join(output)


# 3. Initialize Wikipedia Tool
wikipedia_tool = Tool(
    name="wikipedia",
    func=search_wikipedia,
    description="Search Wikipedia for reliable background information."
)
