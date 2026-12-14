import re

# canonical name -> aliases (lowercase). Matching job skills to LLM output goes through this,
# so "sklearn" and "scikit-learn" are the same skill.
_ALIASES: dict[str, tuple[str, ...]] = {
    "Python": ("python", "python3"),
    "JavaScript": ("javascript", "js", "ecmascript"),
    "TypeScript": ("typescript", "ts"),
    "Java": ("java",),
    "C++": ("c++", "cpp"),
    "SQL": ("sql",),
    "PostgreSQL": ("postgresql", "postgres", "psql"),
    "MySQL": ("mysql",),
    "MongoDB": ("mongodb", "mongo"),
    "Redis": ("redis",),
    "scikit-learn": ("scikit-learn", "sklearn", "scikit learn"),
    "PyTorch": ("pytorch", "torch"),
    "TensorFlow": ("tensorflow", "tf", "keras"),
    "Pandas": ("pandas",),
    "NumPy": ("numpy",),
    "Machine Learning": ("machine learning", "ml"),
    "Deep Learning": ("deep learning", "dl", "neural networks"),
    "NLP": ("nlp", "natural language processing"),
    "Computer Vision": ("computer vision", "cv", "image processing"),
    "LLMs": ("llms", "llm", "large language models", "large language model"),
    "RAG": ("rag", "retrieval augmented generation", "retrieval-augmented generation"),
    "LangChain": ("langchain",),
    "Prompt Engineering": ("prompt engineering",),
    "Vector Databases": ("vector databases", "vector database", "vector db", "faiss", "qdrant",
                         "pinecone", "chromadb", "chroma"),
    "FastAPI": ("fastapi",),
    "Flask": ("flask",),
    "Django": ("django",),
    "Node.js": ("node.js", "nodejs", "node"),
    "React": ("react", "react.js", "reactjs"),
    "REST APIs": ("rest apis", "rest api", "rest", "restful apis", "restful"),
    "Docker": ("docker", "containers", "containerization"),
    "Kubernetes": ("kubernetes", "k8s"),
    "AWS": ("aws", "amazon web services"),
    "GCP": ("gcp", "google cloud", "google cloud platform"),
    "Azure": ("azure",),
    "CI/CD": ("ci/cd", "cicd", "github actions", "jenkins", "gitlab ci"),
    "Git": ("git", "github", "gitlab"),
    "Linux": ("linux", "bash", "shell scripting"),
    "Terraform": ("terraform",),
    "Prometheus": ("prometheus",),
    "Grafana": ("grafana",),
    "Power BI": ("power bi", "powerbi"),
    "Tableau": ("tableau",),
    "Excel": ("excel", "ms excel", "microsoft excel"),
    "Statistics": ("statistics", "statistical analysis", "hypothesis testing"),
    "Data Visualization": ("data visualization", "data visualisation", "matplotlib", "seaborn", "plotly"),
    "MLOps": ("mlops", "mlflow"),
    "Spark": ("spark", "pyspark", "apache spark"),
    "Airflow": ("airflow", "apache airflow"),
}

_LOOKUP: dict[str, str] = {alias: canon for canon, aliases in _ALIASES.items() for alias in aliases}
_LOOKUP.update({canon.lower(): canon for canon in _ALIASES})


def canonical_skill(name: str) -> str:
    """Map a skill name to its canonical form; unknown skills keep their own (trimmed) name."""
    cleaned = " ".join(name.strip().split())
    return _LOOKUP.get(cleaned.lower(), cleaned)


def skill_mentioned(skill: str, text: str) -> bool:
    """True if the skill or any alias appears as a whole word/phrase in text."""
    canon = canonical_skill(skill)
    terms = set(_ALIASES.get(canon, ())) | {canon.lower()}
    lowered = text.lower()
    for term in terms:
        # Very short aliases ("ts", "ml", "cv", "tf") are too ambiguous for free-text matching.
        if len(term) <= 2 and term != canon.lower():
            continue
        if re.search(rf"(?<![\w+#]){re.escape(term)}(?![\w+#])", lowered):
            return True
    return False
