# 📰 News Article RSS Scraper

A Python-based news scraping tool that aggregates articles from multiple **RSS feeds**, fetches their **full text content**, and stores everything in a structured **CSV file** for analysis, NLP, or machine learning workflows.

---

## ✨ Features

- 📡 Aggregates news from multiple trusted RSS sources
- 🧠 Extracts full article text using HTML parsing
- 🧹 Filters short and irrelevant paragraphs
- 🗃️ Exports clean data to CSV
- 🚦 Error handling with request timeouts
- 📈 Scales up to 30,000 articles

---

## 🗂️ Supported News Sources

- BBC News (World, Technology, Business)
- Reuters (World, Technology, Business)
- CNN (World, Technology)
- NPR (World, Technology)
- The Guardian (World, Technology)
- Google News (AI, Space Exploration, Global Warming)

---

## 🛠️ Tech Stack

- Python 3.8+
- feedparser
- requests
- beautifulsoup4
- pandas

---

## 📦 Installation

### 1️⃣ Clone the Repository
```bash
git clone https://github.com/your-username/news-rss-scraper.git
cd news-rss-scraper
```
### 2️⃣ Install Dependencies
```bash
pip install feedparser requests beautifulsoup4 pandas
```
### 🚀 Usage
```bash
python scraper.py
```
### After completion, the following file will be created:

### scraped_articles.csv

# 📄 Output Format

### The generated CSV contains:
### Column	Description
### title	Article headline
### url	Article source URL
### published	Publication date (if available)
### content	Extracted full article text