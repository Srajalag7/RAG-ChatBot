import re
import asyncio
import aiohttp
from datetime import datetime
from typing import List, Dict, Set, Optional, Tuple
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup

from app.config.settings import settings
from app.models.schemas import UrlData, ScrapedDataOutput
from app.services.database_service import database_service


class ScraperService:
    """Service for scraping websites and storing URLs"""
    
    def __init__(self):
        self.settings = settings
    
    async def scrape_site(self, site_name: str, max_depth: int = None) -> ScrapedDataOutput:
        """
        Scrape a site and store all discovered URLs
        
        Args:
            site_name: Name of the site from configuration
            max_depth: Maximum depth for recursive scraping (overrides config)
        
        Returns:
            ScrapedDataOutput with all discovered URLs
        """
        # Get site configuration
        sites_config = self.settings.get_sites_config()
        
        if site_name not in sites_config:
            raise ValueError(f"Site '{site_name}' not found in configuration")
        
        site_configs = sites_config[site_name]
        enabled_urls = [cfg["url"] for cfg in site_configs if cfg.get("enabled", True)]
        
        if not enabled_urls:
            raise ValueError(f"No enabled URLs found for site '{site_name}'")
        
        # Use provided max_depth or fall back to settings
        depth = max_depth if max_depth is not None else self.settings.max_depth
        
        # Get existing URLs from database for this site
        existing_urls = set()
        if database_service.is_connected():
            existing_urls = set(await self._get_existing_urls_from_db(site_name))
            if existing_urls:
                print(f"Found {len(existing_urls)} existing URLs in database for site '{site_name}'")
        
        # Extract all links and process content in a single pass
        all_urls_set: Set[str] = set()
        url_data_list: List[UrlData] = []
        
        async with aiohttp.ClientSession() as session:
            for base_url in enabled_urls:
                print(f"Starting crawl for {base_url} with max_depth={depth}...")
                await self._process_crawl(
                    session,
                    base_url,
                    depth,
                    existing_urls,
                    all_urls_set,
                    url_data_list,
                    site_name
                )
        
        # Calculate content pages count
        content_pages_count = sum(1 for url_data in url_data_list if url_data.content and len(url_data.content) > 0)

        # Create output data
        scraped_at = datetime.now().isoformat()
        output_data = ScrapedDataOutput(
            site_name=site_name,
            base_urls=enabled_urls,
            max_depth=depth,
            total_urls=len(url_data_list),
            total_content_pages=content_pages_count,
            scraped_at=scraped_at,
            urls=url_data_list
        )
        
        return output_data
    
    async def _process_crawl(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        max_depth: int,
        existing_urls: Set[str],
        all_urls_set: Set[str],
        url_data_list: List[UrlData],
        site_name: str
    ):
        """
        Process crawl for a base URL: discover links and extract content in one pass.
        """
        visited_urls: Set[str] = set()
        urls_to_process: List[tuple[str, int]] = [(base_url, 0)]
        
        while urls_to_process:
            current_url, current_depth = urls_to_process.pop(0)
            
            if current_url in visited_urls or current_depth > max_depth:
                continue

            # If we've seen this URL globally in this scrape session, skip reprocessing
            if current_url in all_urls_set:
                 continue

            visited_urls.add(current_url)
            all_urls_set.add(current_url)
            
            print(f"Processing: {current_url} (depth {current_depth})")

            # Fetch and Parse (Once!)
            soup, status_code, title = await self._fetch_soup_async(session, current_url)
            
            # Even if fetch failed, we record the attempt
            content = None

            if soup:
                # Extract links for BFS (only if we are not at max depth)
                if current_depth < max_depth:
                    links = self._extract_links_from_soup(soup, current_url)
                    print(f"Found {len(links)} links from {current_url}")
                    for link in links:
                        if link not in visited_urls and link not in all_urls_set:
                             urls_to_process.append((link, current_depth + 1))

                # Extract Content (if not existing in DB)
                if current_url in existing_urls:
                    print(f"Skipping existing URL content: {current_url}")
                    # We still crawled it to find links, but we don't save content
                else:
                    content_data = self._extract_content_from_soup(soup)
                    content = content_data['content']

                    if content and len(content.strip()) > 0:
                        if database_service.is_connected():
                            await database_service.save_url_with_content(
                                site_name, current_url, current_depth, content, title
                            )

            url_data_list.append(
                UrlData(
                    url=current_url,
                    discovered_at=datetime.now().isoformat(),
                    depth=current_depth,
                    content=content,
                    content_length=len(content) if content else 0,
                    title=title,
                    status_code=status_code
                )
            )

    async def _fetch_soup_async(self, session: aiohttp.ClientSession, url: str) -> Tuple[Optional[BeautifulSoup], int, Optional[str]]:
        """
        Fetches a URL asynchronously and returns the parsed soup, status code, and title.
        Respects request_delay.
        """
        try:
            if self.settings.request_delay > 0:
                await asyncio.sleep(self.settings.request_delay)

            timeout = aiohttp.ClientTimeout(total=self.settings.request_timeout)
            headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
            
            async with session.get(url, timeout=timeout, headers=headers) as response:
                status_code = response.status

                if status_code != 200:
                    return None, status_code, None

                # Read content as bytes to let BeautifulSoup handle encoding
                content = await response.read()
                soup = BeautifulSoup(content, 'html.parser')

                title_tag = soup.find('title')
                title = title_tag.get_text().strip() if title_tag else None

                return soup, status_code, title
            
        except Exception as e:
            print(f"Error fetching {url}: {str(e)}")
            return None, 0, None

    def _extract_links_from_soup(self, soup: BeautifulSoup, url: str) -> List[str]:
        """Extract all valid links from a soup object"""
        links = []
        try:
            for link in soup.find_all('a', href=True):
                href = link['href']
                absolute_url = urljoin(url, href)
                
                if self._is_valid_url(absolute_url, url):
                    links.append(absolute_url)
        except Exception as e:
            print(f"Error extracting links from soup: {str(e)}")
            
        return list(set(links))

    def _extract_content_from_soup(self, soup: BeautifulSoup) -> Dict:
        """Extract cleaned content from soup"""
        try:
            # Create a copy or work on the soup directly?
            # Scripts were removed in original _extract_page_content.
            # Removing them here affects the soup object passed to _extract_links_from_soup?
            # NO, we called _extract_links_from_soup BEFORE this method in _process_crawl.
            # So we are safe to modify soup here.

            for script in soup(["script", "style"]):
                script.decompose()

            main_content = soup.find('main') or soup.find('article') or soup.find('div', class_='content')
            if main_content:
                content = main_content.get_text()
            else:
                content = soup.get_text()

            content = self._normalize_content(content)

            if len(content) > self.settings.max_content_length:
                content = content[:self.settings.max_content_length]

            return {'content': content, 'content_length': len(content)}
            
        except Exception as e:
            print(f"Error extracting content from soup: {str(e)}")
            return {'content': None, 'content_length': 0}

    def _is_valid_url(self, url: str, base_url: str) -> bool:
        """Check if URL is valid for scraping"""
        try:
            parsed_url = urlparse(url)
            parsed_base = urlparse(base_url)
            
            # Must be HTTP/HTTPS
            if parsed_url.scheme not in ['http', 'https']:
                return False
            
            # Must be from same domain
            if parsed_url.netloc != parsed_base.netloc:
                return False
            
            # Skip common non-content URLs
            skip_patterns = [
                '/api/', '/admin/', '/login/', '/logout/', '/register/',
                '.pdf', '.doc', '.docx', '.zip', '.rar', '.exe',
                'mailto:', 'tel:', 'javascript:', '#'
            ]
            
            for pattern in skip_patterns:
                if pattern in url.lower():
                    return False
            
            return True
            
        except Exception:
            return False
    
    def _calculate_url_depth(self, base_url: str, url: str) -> int:
        """Calculate the depth of a URL relative to base URL"""
        base_path = base_url.rstrip("/").split("/")
        url_path = url.rstrip("/").split("/")
        
        # Count additional path segments beyond base
        if len(url_path) > len(base_path):
            return len(url_path) - len(base_path)
        return 0
    
    def _normalize_content(self, content: str) -> str:
        """Normalize and clean content"""
        # Remove extra whitespace
        content = re.sub(r'\s+', ' ', content)
        # Remove leading/trailing whitespace
        content = content.strip()
        return content
    
    async def _get_existing_urls_from_db(self, site_name: str) -> List[str]:
        """Check if site already has URLs in database"""
        try:
            if not database_service.is_connected():
                return []
            
            # Get site ID first
            site_result = database_service.client.table("sites")\
                .select("id")\
                .eq("name", site_name)\
                .execute()
            
            if not site_result.data:
                return []
            
            site_id = site_result.data[0]["id"]
            
            # Get URLs for the site
            urls_result = database_service.client.table("scraped_urls")\
                .select("url")\
                .eq("site_id", site_id)\
                .execute()
            
            return [url["url"] for url in urls_result.data]
            
        except Exception as e:
            print(f"Error checking existing URLs: {str(e)}")
            return []
    
    def get_available_sites(self) -> Dict[str, List[Dict[str, any]]]:
        """Get all available sites from configuration"""
        return self.settings.get_sites_config()


# Global scraper service instance
scraper_service = ScraperService()
