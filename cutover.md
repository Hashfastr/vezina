Looks like this project is going into production. I need the following things. All writing needs to be very concise so it can be easily read through discord on a phone.

## Cutover procedures
This bot is going to be put into an existing server so I need this:
- Put old channels to the side and hidden from those who are not moderators
- Choose old channels and replace new channels with it.
  - Old General to new General, don't lose content.
- An annoucement message that talks about the new structure and features.
- Implement a few features, I will describe in the Features section

## Moderation tools
- Channels (all moderators only)
  - Moderators
  - Logging
    - All moderator actions, muting, message removal, user leaves and joins, etc
    - Not webhooks, needs to be vertically concise.
    - Log everything server side for future lookback if needed, place in nice searchable json if it isn't already in the format.
  - Feedback
- Commands
  - `/feedback`, accessible to everyone, anonymous feedback to moderators in the feedback channel

## Announcement
I need a long message describing features in a concise way, give the basic minimum functionality commands.
Once developed, I want you to store in a markdown document which can be easily edited so it can update the message.
Fix any spelling, fill out if requested.

### Introduction
This is a rebuild of freaks seeking a more structured approach to a hockey server. This is fronted by a bot called Vezina, much like it's namesake it's focus is to protect this community.

You'll find many features similar to the infamous HC server, with many improvements. Some improvements such as detailed penalty messages have been recently added to HC, it's no coincidence, I've forwarded a few messages from Vezina's test server to HC. I (Hashfastr) have further commentary on this, but I'll drop it here.

### Target
Following a number of lessons, here and HC, we're pursuing a radical moderation approach.
We're going to follow a scheme of tiered moderation:

1. Owner - Responsible for ensuring server direction is kept
2. Moderators - Manage rules and enforcement, maintain the community umbrella, team agnostic
3. Team Moderators - Can manage the their own team, and the people in it

With this each tier handles their scope of responsibilities, and allows other's to hold theirs. Each tier answers to the tier above, much like other management (or military if you'd like) chains work. 

I believe the above structure helps resolve issues seen in HC, namely Cat both being the owner, and a moderator. Additionally team bias brings it into 'Team Moderator' activities. The mixture of these hats top to bottom create impersonal and, to some, an oppressive behavior. Team bias should not influence moderation, and moderation should not be defined by the owner, and with that, the owner should not try to define the community.

### Ruleset
We're pursuing an MPA PG-13 rating for this server, we hope this can find a good balance for appropriateness and adult themes. Previous complaints have resided with what is and isn't ok in such a server where both minors and geriatrics reside. Such a rating is both known and defined.

(Summarize PG-13 rules here: https://www.filmratings.com/wp-content/uploads/2025/08/rating_rules.pdf)

As things grow we will transparently update rules, and hopefuly references as to why.

### Tutorial
(summarize the basic commands for this server, leave any other non-immediate as an 'over deliver' auto discovery, just get them started)

### Feedback
`/feedback` allows for anonymous feedback to the moderators. If vezina takes action, include a message (only seen by the user) that talks about `/feedback`

## Features
Need to exile a list of users we don't like to a single channel, should happen on join, they should never see the channels themselves.

---

I'll probably have more




Spread out agents
