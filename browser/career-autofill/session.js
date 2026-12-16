chrome.tabs.onRemoved.addListener(id => chrome.storage.session.remove(`career:${id}`));
