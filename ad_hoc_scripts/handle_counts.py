"""Read-only preflight. Report counts only, never usernames or account details."""
from collections import Counter
from google.cloud import datastore


def summarize(rows):
    counts = Counter(row['username'] for row in rows if row.get('username'))
    duplicates = [n for n in counts.values() if n > 1]
    return {'occupied': len(counts), 'ambiguous': len(duplicates), 'affected': sum(duplicates)}


if __name__ == '__main__':
    users = datastore.Client(project='crockersrules-hrd').query(kind='User', projection=['username'])
    print(summarize(users.fetch()))
