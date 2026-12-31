"""Drafts emails to CRM leads. A person approves each one outside the chat; only then is it sent.

Two processes with two credentials:
  * the MCP server (server.py) uses the READ-ONLY Odoo key and has no code path that sends;
  * the approval command (approve.py) is run by a person in a terminal and alone holds the sender key.
"""
