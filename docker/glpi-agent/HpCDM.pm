package GLPI::Agent::SNMP::HpCDM;
use strict;
use warnings;
use JSON::PP ();
use LWP::UserAgent ();

# Only trust the actual SNMP transport target, never URLs or IPs from MIB fields.
sub _peer {
    my ($d) = @_;
    my $s = $d->{snmp} or return;
    return unless $s->isa('GLPI::Agent::SNMP::Live');
    my $ip = $s->peer_address() // '';
    return unless $ip =~ /\A(?:10\.|172\.(?:1[6-9]|2[0-9]|3[01])\.|192\.168\.)/;
    my @parts = split /\./, $ip, -1;
    return unless @parts == 4 && !grep { !/\A(?:0|[1-9][0-9]{0,2})\z/ || $_ > 255 } @parts;
    return $ip;
}

sub _get {
    my ($ip,$path) = @_;
    # No credentials, proxy, redirects or cookies. Printers use self-signed TLS.
    my $data = eval {
        my $ua = LWP::UserAgent->new(timeout=>2, max_redirect=>0, max_size=>524288,
            protocols_allowed=>['https'], env_proxy=>0,
            ssl_opts=>{verify_hostname=>0, SSL_verify_mode=>0});
        my $res = $ua->get("https://$ip$path", Accept=>'application/json', 'Accept-Encoding'=>'identity');
        die 'response' unless $res->code == 200 && !$res->header('Client-Aborted') && length($res->content)<=524288;
        JSON::PP->new->utf8->max_depth(40)->decode($res->content);
    };
    return ref($data) eq 'HASH' ? $data : {};
}

sub _number {
    my ($out,$tag,$value,$limit) = @_;
    return unless defined($value) && !ref($value) && $value =~ /\A[0-9]{1,10}\z/ && $value <= $limit;
    return if defined($out->{$tag}) && $out->{$tag} =~ /\A[0-9]+\z/ && $out->{$tag} <= $limit;
    $out->{$tag} = 0+$value;
}

sub enrich {
    my ($d,$id) = @_;
    return if $ENV{GLPI_HP_CDM_DISABLED} || !$id || $id !~ m{(?:^|;)CDMDIS:/cdm/servicesDiscovery(?:;|$)}i;
    return unless ($d->{INFO}->{TYPE}//'') eq 'PRINTER';
    my $ip = _peer($d) or return;
    if (!$d->{INFO}->{SERIAL}) {
        my $serial = _get($ip,'/cdm/system/v1/identity')->{serialNumber};
        $d->{INFO}->{SERIAL} = $serial if defined($serial) && $serial =~ /\A[A-Za-z0-9._-]{3,100}\z/ && $serial !~ /^(?:unknown|none|null)$/i;
    }
    my $u = _get($ip,'/cdm/deviceUsage/v1/lifetimeCounters');
    my $pc = $d->{PAGECOUNTERS} || {};
    for my $map (
        [TOTAL=>qw(printUsage impressions total)], [BLACK=>qw(printUsage impressions monochrome)],
        [COLOR=>qw(printUsage impressions color)], [COPYTOTAL=>qw(printUsage copyImpressions total)],
        [SCANNED=>qw(scanUsage totalImages)], [SCAN_COPY=>qw(scanUsage copyImages)],
        [SCAN_SEND=>qw(scanUsage sendImages)], [SCAN_FAX=>qw(scanUsage faxImages)],
        [SHEETS_TOTAL=>qw(printUsage sheets total)], [SHEETS_SIMPLEX=>qw(printUsage sheets simplex)],
        [SHEETS_DUPLEX=>qw(printUsage sheets duplex)]) {
        my ($tag,@keys)=@$map;
        my $val=$u;
        for (@keys) { $val=ref($val) eq 'HASH' ? $val->{$_} : undef; }
        _number($pc,$tag,$val,2147483647);
    }
    $d->{PAGECOUNTERS}=$pc if keys %$pc;
    my $items = _get($ip,'/cdm/supply/v1/suppliesPublic')->{suppliesList};
    return unless ref($items) eq 'ARRAY';
    my %tags = (K=>'TONERBLACK', C=>'TONERCYAN', M=>'TONERMAGENTA', Y=>'TONERYELLOW');
    my $cart = $d->{CARTRIDGES} || {};
    for my $item (@$items) {
        next unless ref($item) eq 'HASH';
        my $type = $item->{supplyType} // '';
        if ($type eq 'tonerCartridge') {
            my $tag = $tags{$item->{supplyColorCode}//''} or next;
            _number($cart,$tag,$item->{percentLifeDisplay},100);
        } elsif ($type eq 'imageTransferKit') {
            my $state=uc($item->{supplyState}//'');
            $cart->{TRANSFERKIT} //= $state if $state =~ /\A(?:OK|WARNING)\z/;
        }
    }
    $d->{CARTRIDGES}=$cart if keys %$cart;
}
1;
