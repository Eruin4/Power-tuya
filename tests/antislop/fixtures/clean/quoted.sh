#!/bin/sh
printf '%s\n' '# TODO: string content'
printf '%s\n' "a # Step 1: string content"
url='http://localhost/#fragment'
# Retry only after querying the device to avoid duplicate writes.
retry
