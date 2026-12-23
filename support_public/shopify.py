"""Shopify Admin GraphQL reads with explicit scope and pagination checks."""
from datetime import datetime, timezone
import json
import os
import re
from urllib.parse import urlencode
from urllib.request import Request, urlopen, HTTPRedirectHandler, build_opener

from public_support import secret_path, settings
from support_public.state import atomic_json


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError('Credential-bearing Shopify request refused a redirect')


def shop_host(config):
    shop = config['shopify']['shop']
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9-]*\.myshopify\.com', shop):
        raise ValueError('Shopify shop must be the exact store.myshopify.com hostname, with no path')
    if shop == 'your-store.myshopify.com':
        raise ValueError('Replace the example Shopify hostname before connecting')
    return shop


def fetch_json(url, data, headers):
    request = Request(url, data=data, headers=headers)
    try:
        with build_opener(NoRedirect()).open(request, timeout=30) as response:
            return json.load(response)
    except Exception:
        # Do not expose response bodies, tokens or customer records through CLI errors.
        raise RuntimeError('Shopify request failed; check credentials, scopes and API version privately') from None


def access_token(config):
    direct = os.environ.get('SHOPIFY_ACCESS_TOKEN')
    if direct:
        return direct
    path = secret_path('shopify.json')
    if not path.is_file():
        raise RuntimeError('Save your own Shopify credentials in .secrets/shopify.json; see references/shopify.md')
    value = json.loads(path.read_text())
    if value.get('shop') != shop_host(config):
        raise RuntimeError('Shopify credentials do not match the configured store')
    if value.get('access_token') and (not value.get('expires_at') or value['expires_at'] > datetime.now(timezone.utc).timestamp() + 60):
        return value['access_token']
    if not value.get('client_id') or not value.get('client_secret'):
        raise RuntimeError('Shopify token expired; supply a refreshed token or your eligible app credentials')
    response = fetch_json('https://' + shop_host(config) + '/admin/oauth/access_token',
        urlencode({'grant_type': 'client_credentials', 'client_id': value['client_id'],
                   'client_secret': value['client_secret']}).encode(),
        {'Content-Type': 'application/x-www-form-urlencoded'})
    if not response.get('access_token') or not response.get('expires_in'):
        raise RuntimeError('No verified Shopify token returned')
    value.update(access_token=response['access_token'],
                 expires_at=datetime.now(timezone.utc).timestamp() + int(response['expires_in']))
    atomic_json(path, value)
    return value['access_token']


def graphql(query, variables=None, *, config=None):
    config = config or settings(required=True)
    if config['shopify']['mode'] != 'api':
        raise RuntimeError('Claude connector mode: use the tools in the authenticated Claude conversation, not Python')
    if not query.lstrip().startswith('query'):
        raise ValueError('The public setup client accepts named GraphQL queries only, not mutations')
    version = config['shopify']['api_version']
    if not re.fullmatch(r'20\d{2}-(01|04|07|10)', version):
        raise ValueError('Set a supported stable Shopify API version')
    result = fetch_json(f'https://{shop_host(config)}/admin/api/{version}/graphql.json',
        json.dumps({'query': query, 'variables': variables or {}}).encode(),
        {'Content-Type': 'application/json', 'X-Shopify-Access-Token': access_token(config)})
    if result.get('errors') or not isinstance(result.get('data'), dict):
        raise RuntimeError('Shopify did not return complete verified data; no result accepted')
    return result['data']


def doctor():
    config = settings(required=True)
    data = graphql('query SupportConnection { shop { myshopifyDomain } currentAppInstallation { accessScopes { handle } } }', config=config)
    if data['shop']['myshopifyDomain'].casefold() != shop_host(config).casefold():
        raise RuntimeError('Shopify returned a different store')
    actual = {item['handle'] for item in data['currentAppInstallation']['accessScopes']}
    missing = set(config['shopify']['required_read_scopes']) - actual
    if missing:
        raise RuntimeError('Shopify missing configured read scopes: ' + ', '.join(sorted(missing)))
    return {'shopify': 'verified', 'required_read_scopes': 'verified'}


def order_by_number(number):
    number = str(number).lstrip('#')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', number):
        raise ValueError('Use an exact order name, without search operators')
    data = graphql('''query SupportOrder($q:String!) { orders(first:100,query:$q) {
      nodes { id name email createdAt displayFinancialStatus displayFulfillmentStatus }
      pageInfo { hasNextPage endCursor }
    } }''', {'q': 'name:#' + number})['orders']
    if data['pageInfo']['hasNextPage']:
        raise RuntimeError('Order lookup is not exact; do not accept a partial result')
    matches = [item for item in data['nodes'] if item['name'].lstrip('#').casefold() == number.casefold()]
    if len(matches) != 1:
        raise RuntimeError('Order reference did not resolve uniquely')
    return matches[0]
