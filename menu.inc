<?php
$entries = [ ['text'=>'SantaLink Mailbox & BOCA','type'=>'status','page'=>'status.php','wrap'=>1], ['text'=>'SantaLink Help','type'=>'help','page'=>'help.php','wrap'=>1] ];
foreach ($entries as $entry) { if ($entry['type'] !== $menu) continue;
 echo '<li><a href="plugin.php?plugin=' . rawurlencode($plugin) . '&amp;page=' . rawurlencode($entry['page']) . '">' . htmlspecialchars($entry['text'],ENT_QUOTES,'UTF-8') . '</a></li>';
}
?>
