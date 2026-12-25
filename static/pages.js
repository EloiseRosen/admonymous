// Loaded with defer. Modified clicks still open the logout confirmation page.
document.getElementById('logout-link')?.addEventListener('click', event => {
  if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  document.getElementById('logout-form').submit();
});

document.getElementById('delete-account')?.addEventListener('click', () => {
  if (confirm("Are you sure you want to delete your username? This won't affect your Google account, but will delete all of the feedback people have left for you.")) {
    document.getElementById('delete-account-form').submit();
  }
});

for (const link of document.querySelectorAll('[data-delete-response]')) {
  link.addEventListener('click', () => {
    if (confirm('Are you sure you want to delete this message?')) {
      document.getElementById('delete-response-id').value = link.dataset.deleteResponse;
      document.getElementById('delete-response-form').submit();
    }
  });
}

for (const element of document.querySelectorAll('.local-date')) {
  const date = new Date(element.dataset.createdAt);
  if (!Number.isNaN(date.getTime())) {
    element.textContent = date.toLocaleDateString(undefined, { dateStyle: 'medium' });
  }
}
