import requests
import random
from bs4 import BeautifulSoup
import time
from datetime import datetime
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

# Implements various queries to Wikidot engine through its AJAX facilities


class WikidotError(RuntimeError):
	"""An HTTP or AJAX failure returned by Wikidot."""


class Wikidot:
	def __init__(self, site):
		self.site = site		# Wikidot site to query
		self.delay = 200		# Delay between requests in msec
		self.debug = True		# Print debug messages
		self.next_timeslot = time.time()	# Can call immediately


	# To honor usage rules, we wait for self.delay between requests.
	# Low-level query functions call this before every request to Wikidot./
	def _wait_request_slot(self):
		tm = time.time()
		if self.next_timeslot - tm > 0:
			time.sleep(self.next_timeslot - tm)
		self.next_timeslot = tm + self.delay / 1000
		pass

	# Makes a Wikidot AJAX query. Returns the response+title or throws an error.
	def queryex(self, params):
		token = "".join(random.choice('abcdefghijklmnopqrstuvwxyz0123456789') for i in range(8))
		cookies = {"wikidot_token7": token}
		params['wikidot_token7'] = token

		if self.debug:
			print(params)
			print(cookies)

		self._wait_request_slot()
		req = requests.request('POST', self.site+'/ajax-module-connector.php', data=params, cookies=cookies)
		context = '{} (page_id={}, revision_id={})'.format(
			params.get('moduleName'), params.get('page_id'), params.get('revision_id'))
		try:
			req.raise_for_status()
			json = req.json()
		except (requests.RequestException, ValueError) as exc:
			raise WikidotError('Wikidot {}: HTTP {}; response: {}'.format(
				context, req.status_code, req.text[:2000])) from exc
		if isinstance(json, dict) and json.get('status') == 'ok':
			return json['body'], (json['title'] if 'title' in json else '')
		else:
			raise WikidotError('Wikidot {}: HTTP {}; response: {}'.format(
				context, req.status_code, req.text[:2000]))

	# Same but only returns the body, most responses don't have titles
	def query(self, params):
		return self.queryex(params)[0]


	# List all pages for the site.

	# Raw version — fetches a single page of results (Wikidot caps perPage at 250).
	# For the supported formats (module_body) see:
	# See https://github.com/gabrys/wikidot/blob/master/php/modules/list/ListPagesModule.php
	def list_pages_raw(self, limit, page=1):
		per_page = min(limit, 250) if limit else 250
		res = self.query({
		  'moduleName': 'list/ListPagesModule',
		  'limit': limit if limit else '250',
		  'perPage': per_page,
		  'p': page,
		  'module_body': '%%page_unix_name%%',
		  'separate': 'false',
		  'order': 'dateCreatedDesc',  # This way limit makes sense. This is also the default
		})
		return res

	# Client version — paginates automatically to return all pages.
	# Wikidot caps perPage at 250, so we paginate until we get a partial page.
	def list_pages(self, limit):
		pages = []
		page_num = 1
		per_page = 250
		while True:
			raw = self.list_pages_raw(limit, page=page_num).replace('<br/>',"\n")
			soup = BeautifulSoup(raw, 'html.parser')
			first_div = soup.find('div')
			p_tag = first_div.find('p') if first_div else None
			if p_tag is None:
				break
			batch = [e for e in p_tag.text.split('\n') if e.strip()]
			if not batch:
				break
			pages.extend(batch)
			if limit and len(pages) >= limit:
				pages = pages[:limit]
				break
			# A partial page means we've reached the end
			if len(batch) < per_page:
				break
			page_num += 1
		return pages

	def get_sitemap_entries(self):
		try:
			req = requests.get(self.site + '/sitemap.xml', timeout=30)
			if req.status_code != 200:
				return None

			root = ET.fromstring(req.text)
			namespace = {'ns': 'http://www.sitemaps.org/schemas/sitemap/0.9'}
			entries = {}

			for url in root.findall('ns:url', namespace):
				loc = url.find('ns:loc', namespace)
				lastmod = url.find('ns:lastmod', namespace)

				if loc is not None and loc.text:
					# Compare hosts independently of HTTP/HTTPS. Never turn a
					# foreign URL or the site root into a page name.
					page_url = urlsplit(loc.text.strip())
					site_url = urlsplit(self.site)
					if (page_url.scheme not in ('http', 'https')
						or page_url.hostname != site_url.hostname
						or page_url.username is not None
						or page_url.port not in (None, 80 if page_url.scheme == 'http' else 443)):
						continue
					page_name = page_url.path.strip('/')
					if not page_name:
						continue

					ts = None
					if lastmod is not None and lastmod.text:
						try:
							ts = datetime.fromisoformat(lastmod.text).timestamp()
						except ValueError:
							ts = None

					if page_name not in entries:
						entries[page_name] = ts
					elif ts is None or entries[page_name] is None:
						entries[page_name] = None
					elif ts > entries[page_name]:
						entries[page_name] = ts

			return sorted(entries.items())
		except Exception as e:
			if self.debug:
				print("Sitemap error: ", e)
			return None

	def get_pages_from_sitemap(self, since_time):
		entries = self.get_sitemap_entries()
		if entries is None:
			return None
		return [
			page_name
			for page_name, ts in entries
			if since_time <= 0 or ts is None or ts > since_time
		]


	# Retrieves internal page_id by page unix_name.
	# Page IDs are required for most of page functions.

	def get_page_id(self, page_unix_name):
		# The only freaking way to get page ID is to load the page! Wikidot!
		self._wait_request_slot()
		req = requests.request('GET', self.site+'/'+page_unix_name)
		if req.status_code == 404:
			return None
		req.raise_for_status()
		soup = BeautifulSoup(req.text, 'html.parser')
		if soup.head is None:
			raise WikidotError('Page {} returned no HTML head (HTTP {})'.format(page_unix_name, req.status_code))
		for item in soup.head.find_all('script'):
			text = item.text
			pos = text.find("WIKIREQUEST.info.pageId = ")
			if pos >= 0:
				pos += len("WIKIREQUEST.info.pageId = ")
				crlf = text.find(";", pos)
				if crlf >= 0:
					return int(text[pos:crlf])
				else:
					return int(text[pos:])
		return None


	# Retrieves a list of revisions for a page.
	# See https://github.com/gabrys/wikidot/blob/master/php/modules/history/PageRevisionListModule.php

	# Raw version
	def get_revisions_raw(self, page_id, limit):
		if not page_id:
			raise ValueError('A page ID is required to fetch revisions')
		res = self.query({
		  'moduleName': 'history/PageRevisionListModule',
		  'page_id': page_id,
		  'page': '1',
		  'perpage': limit if limit else '10000',
		  'options': '{"all":true}'
		})

		soup = BeautifulSoup(res, 'html.parser')
		return soup.table.contents

	# Client version
	def get_revisions(self, page_id, limit):
		revs = []
		for tr in self.get_revisions_raw(page_id, limit):
			if tr.name != 'tr': continue # there's a header + various junk

			# RevID is stored as a value of an INPUT field
			rev_id = tr.input['value'] if tr.input else None
			if rev_id is None: continue # can't parse

			# Unixtime is stored as a CSS class time_*
			rev_date = 0
			date_span = tr.find("span", attrs={"class": "odate"})
			if date_span is not None:
				for cls in date_span['class']:
					if cls.startswith('time_'):
						rev_date = int(cls[5:])

			# Username in a last <a> under <span class="printuser">
			user_span = tr.find("span", attrs={"class": "printuser"})
			for last_a in user_span.find_all('a'): pass
			rev_user = last_a.getText() if last_a else None


			# Comment is in the last TD of the row
			last_td = None
			for last_td in tr.find_all('td'): pass
			rev_comment = last_td.getText() if last_td else ""

			revs.append({
				'id': rev_id,
				'date': rev_date,
				'user': rev_user,
				'comment': rev_comment,
			})
		return revs


	# Retrieves revision source for a revision.
	# There's no raw version because there's nothing else in raw.
	def get_revision_source(self, rev_id):
		res = self.query({
		  'moduleName': 'history/PageSourceModule',
		  'revision_id': rev_id,
		  # We don't need page id
		})
		# The source is HTMLified but BeautifulSoup's getText() will decode that
		# - htmlentities
		# - <br/>s in place of linebreaks
		# - random real linebreaks (have to be ignored)
		soup = BeautifulSoup(res, 'html.parser')
		return soup.div.getText().lstrip(' \r\n')

	# Retrieves the rendered version + additional info unavailable in get_revision_source:
	# * Title
	# * Unixname at the time
	def get_revision_version_raw(self, rev_id):
		res = self.queryex({
		  'moduleName': 'history/PageVersionModule',
		  'revision_id': rev_id,
		})
		return res

	def get_revision_version(self, rev_id):
		res = self.get_revision_version_raw(rev_id) # this has title!
		soup = BeautifulSoup(res[0], 'html.parser')

		# First table is a flyout with revision details. Remove and study it.
		unixname = None
		details = soup.find("div", attrs={"id": "page-version-info"}).extract()
		for tr in details.find_all('tr'):
			tds = tr.find_all('td')
			if len(tds) < 2: continue
			if tds[0].getText().strip() == 'Page name:':
				unixname = tds[1].getText().strip()

		return {
		  'rev_id': rev_id,
		  'unixname': unixname,
		  'title': res[1],
		  'content': str(soup), # only content remains
		}
